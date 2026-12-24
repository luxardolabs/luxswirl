"""A name people read and search for holds only what its own search can find.

The list searches (`SearchFilter`, `TagFilter`, the MCP `text_arg`) refuse a
control character (NUL among them), a lone surrogate, a line or paragraph
separator and the bidi embedding, override and isolate characters. A check,
alert or notification-provider name is held to exactly that set on every path
that writes one (admin API, MCP, web forms, clone, bulk create, import), so a
stored name is always findable by its own text, and no bidi override in it can
reorder what other users read in lists and notifications.

A row stored before the refusal keeps working: an edit that leaves its name as
it is (the web forms post it unchanged) changes the other fields, an export
carries it as stored, and an import that overwrites it by name is not refused.
"""

from __future__ import annotations

import unicodedata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import pytest_asyncio
from app.core import rate_limit
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.mcp.server import MCPAuthMiddleware, mcp_server
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.notification_provider_model import NotificationProvider
from app.schemas.admin_check_schema import AdminCheckClone
from app.schemas.alert_schema import AlertCreate, AlertUpdate
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.base_schema import refuse_search_controls
from app.schemas.check_schema import BulkCheckCreateRequest, CheckCreate, CheckUpdate
from app.schemas.notification_provider_schema import (
    NotificationProviderCreate,
    NotificationProviderUpdate,
)
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.envelope import api_body
from fixtures.factories import (
    make_agent,
    make_alert,
    make_check,
    make_notification_provider,
    make_user,
)
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.routing import Mount

CHECKS = "/api/v1/admin/checks"
ALERTS = "/api/v1/admin/alerts"
PROVIDERS = "/api/v1/admin/notification-providers"
HOOK = "https://hooks.example.test/api/webhook/hook-id"
TRIGGER = {
    "trigger_type": "status_change",
    "trigger_config": {"on_status": ["error"], "consecutive_failures": 2},
}

REASON = "control characters"
NAME_FIELDS = {"display_name", "name", "friendly_name"}

# NUL, a right-to-left override, a left-to-right isolate.
BAD_NAMES = ["web\x00edge", "admin‮gpj.exe", "web⁦edge"]
BAD_IDS = ["nul", "rlo", "lri"]
# What a stored row can hold of them: PostgreSQL refuses a NUL.
STORED_BAD = "legacy‮name"

# Names the create path must take, each findable by its own exact text.
TRICKY_NAMES = [
    "family \U0001f468‍\U0001f469‍\U0001f467",  # ZWJ emoji sequence
    "می‌خواهم",  # ZWNJ (Persian)
    "hyphen­ated",  # soft hyphen
    "café résumé",  # precomposed accents
    "café",  # combining accent
    "监控服务器",  # CJK
    "\U0001f680 launch",  # emoji
    "Straße",  # casefolds to "strasse"
    "50%_off [prod]",  # LIKE metacharacters
]


# ── The type: exactly what search refuses ───────────────────────────────────


_NAME_SCHEMAS: list[tuple[type, dict[str, Any], str]] = [
    (CheckCreate, {"check_type": "ping", "target": "127.0.0.1"}, "display_name"),
    (CheckUpdate, {}, "display_name"),
    (BulkCheckCreateRequest, {"url": "https://example.com"}, "display_name"),
    (AdminCheckClone, {}, "display_name"),
    (AlertCreate, TRIGGER, "name"),
    (AlertUpdate, {}, "name"),
    (
        NotificationProviderCreate,
        {"provider_type": "webhook", "config": {"post_url": HOOK}},
        "friendly_name",
    ),
    (NotificationProviderUpdate, {}, "friendly_name"),
]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("schema", "base", "field"),
    _NAME_SCHEMAS,
    ids=[f"{s.__name__}.{f}" for s, _, f in _NAME_SCHEMAS],
)
@pytest.mark.parametrize("bad", BAD_NAMES, ids=BAD_IDS)
def test_a_name_holding_what_search_refuses_is_refused(
    schema: type, base: dict[str, Any], field: str, bad: str
) -> None:
    with pytest.raises(ValidationError, match="control characters"):
        schema(**base, **{field: bad})


def _search_refuses(text: str) -> bool:
    try:
        refuse_search_controls(text)
    except ValueError:
        return True
    return False


def _name_refuses(text: str) -> bool:
    try:
        CheckUpdate(display_name=text)
    except ValidationError:
        return True
    return False


@pytest.mark.unit
def test_a_name_refuses_exactly_what_search_refuses() -> None:
    """Over every code point of the Basic Multilingual Plane and one of each
    category beyond it, a name is refused exactly when a search for it would be."""
    astral = {unicodedata.category(chr(cp)): chr(cp) for cp in range(0x10000, 0x30000)}
    differ = [
        f"U+{ord(c):04X}"
        for c in [chr(cp) for cp in range(0x10000)] + list(astral.values())
        if _search_refuses(f"a{c}b") != _name_refuses(f"a{c}b")
    ]
    assert differ == [], differ[:20]


@pytest.mark.unit
@pytest.mark.parametrize("name", TRICKY_NAMES)
def test_a_tricky_but_readable_name_is_taken(name: str) -> None:
    assert (
        CheckCreate(
            display_name=name, check_type="ping", target="127.0.0.1"
        ).display_name
        == name
    )


# ── Clients ──────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def api() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _token(db: AsyncSession, role: str = "admin") -> str:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=f"names-{role}", scopes=["*"])
    )
    return plaintext


async def _bearer(db: AsyncSession) -> dict[str, str]:
    return {"Authorization": f"Bearer {await _token(db)}"}


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    admin = make_user(role="admin")
    db.add(admin)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, admin.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, token)
        yield c


async def _check(db: AsyncSession, **overrides: Any) -> Check:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, **overrides)
    db.add(check)
    await db.flush()
    return check


async def _alert(db: AsyncSession, **overrides: Any) -> Alert:
    alert = make_alert(**overrides)
    db.add(alert)
    await db.flush()
    return alert


async def _provider(db: AsyncSession, **overrides: Any) -> NotificationProvider:
    provider = make_notification_provider(**overrides)
    db.add(provider)
    await db.flush()
    return provider


# ── Admin API: every name write is a 422 ────────────────────────────────────


@pytest.mark.integration
@pytest.mark.parametrize("bad", BAD_NAMES, ids=BAD_IDS)
async def test_the_admin_api_refuses_a_bad_check_name(
    db: AsyncSession, api: AsyncClient, bad: str
) -> None:
    headers = await _bearer(db)
    check = await _check(db)
    agent_id = str(check.agent_id)

    responses = {
        "create": await api.post(
            CHECKS,
            json={
                "agent_id": agent_id,
                "display_name": bad,
                "check_type": "ping",
                "target": "127.0.0.1",
            },
            headers=headers,
        ),
        "update": await api.patch(
            f"{CHECKS}/{check.id}", json={"display_name": bad}, headers=headers
        ),
        "clone": await api.post(
            f"{CHECKS}/{check.id}/clone", json={"display_name": bad}, headers=headers
        ),
        "bulk create": await api.post(
            f"{CHECKS}/bulk/create",
            json={
                "agent_id": agent_id,
                "items": [{"url": "https://example.com", "display_name": bad}],
            },
            headers=headers,
        ),
    }

    assert {k: r.status_code for k, r in responses.items()} == dict.fromkeys(
        responses, 422
    ), {k: r.text[:200] for k, r in responses.items()}
    # The envelope names the field refused, never the value.
    fields = {k: [e["loc"] for e in r.json()["errors"]] for k, r in responses.items()}
    assert all(
        locs and locs[0].rsplit(".", 1)[-1] in NAME_FIELDS for locs in fields.values()
    ), fields
    await db.refresh(check)
    assert check.display_name != bad


@pytest.mark.integration
@pytest.mark.parametrize("bad", BAD_NAMES, ids=BAD_IDS)
async def test_the_admin_api_refuses_a_bad_alert_or_provider_name(
    db: AsyncSession, api: AsyncClient, bad: str
) -> None:
    headers = await _bearer(db)
    alert = await _alert(db)
    provider = await _provider(db)

    responses = {
        "alert create": await api.post(
            ALERTS, json={"name": bad, **TRIGGER}, headers=headers
        ),
        "alert update": await api.patch(
            f"{ALERTS}/{alert.id}", json={"name": bad}, headers=headers
        ),
        "provider create": await api.post(
            PROVIDERS,
            json={
                "provider_type": "webhook",
                "friendly_name": bad,
                "config": {"post_url": HOOK},
            },
            headers=headers,
        ),
        "provider update": await api.patch(
            f"{PROVIDERS}/{provider.id}",
            json={"friendly_name": bad},
            headers=headers,
        ),
    }

    assert {k: r.status_code for k, r in responses.items()} == dict.fromkeys(
        responses, 422
    ), {k: r.text[:200] for k, r in responses.items()}
    # The envelope names the field refused, never the value.
    fields = {k: [e["loc"] for e in r.json()["errors"]] for k, r in responses.items()}
    assert all(
        locs and locs[0].rsplit(".", 1)[-1] in NAME_FIELDS for locs in fields.values()
    ), fields


# ── Import: a new name is held to it, an existing one is matched ───────────


@pytest.mark.integration
@pytest.mark.parametrize("bad", BAD_NAMES, ids=BAD_IDS)
async def test_an_import_refuses_a_bad_new_name_as_that_entry_s_error(
    db: AsyncSession, bad: str
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()

    result = await CheckTransferCoreService.bulk_import_checks(
        db,
        agent.id,
        [
            {"name": bad, "check_type": "ping", "target": "127.0.0.1"},
            {"name": "fine", "check_type": "ping", "target": "127.0.0.1"},
        ],
        overwrite=False,
        actor_is_admin=True,
    )

    assert result["created"] == 1, result
    assert len(result["errors"]) == 1, result
    # A NUL was refused before, as text no column stores; the rest as control
    # characters. Either way the entry's error names its name.
    assert result["errors"][0]["error"].split(":")[0] in NAME_FIELDS, result
    names = (
        await db.scalars(select(Check.display_name).where(Check.agent_id == agent.id))
    ).all()
    assert names == ["fine"]


@pytest.mark.integration
async def test_an_import_overwrites_a_check_whose_stored_name_is_bad(
    db: AsyncSession,
) -> None:
    check = await _check(db, display_name=STORED_BAD, interval_seconds=60)

    result = await CheckTransferCoreService.bulk_import_checks(
        db,
        check.agent_id,
        [
            {
                "name": STORED_BAD,
                "check_type": "ping",
                "target": "127.0.0.1",
                "interval": 120,
            }
        ],
        overwrite=True,
        actor_is_admin=True,
    )

    assert (result["updated"], result["errors"]) == (1, []), result
    await db.refresh(check)
    assert check.interval_seconds == 120


@pytest.mark.integration
async def test_an_export_carries_a_bad_stored_name_as_stored(
    db: AsyncSession, api: AsyncClient
) -> None:
    check = await _check(db, display_name=STORED_BAD)

    resp = await api.get(
        f"/api/v1/admin/agents/{check.agent_id}/checks/export",
        headers=await _bearer(db),
    )

    assert resp.status_code == 200, resp.text
    assert [c["name"] for c in api_body(resp)["checks"]] == [STORED_BAD]


# ── MCP ──────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def _mcp() -> AsyncIterator[httpx.AsyncClient]:
    rate_limit.credential_attempts.reset()
    rate_limit.mcp_token_calls.reset()
    manager = StreamableHTTPSessionManager(
        app=mcp_server, json_response=True, stateless=True
    )
    mcp_app = Starlette(
        routes=[Mount("/mcp", app=MCPAuthMiddleware(StreamableHTTPASGIApp(manager)))]
    )
    async with (
        manager.run(),
        httpx.AsyncClient(
            transport=ASGITransport(app=mcp_app, client=("127.0.0.1", 123)),
            base_url="http://testserver",
            timeout=30,
        ) as client,
    ):
        yield client


async def _call(
    client: httpx.AsyncClient, token: str, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    response = await client.post(
        "/mcp/",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    body = api_body(response)
    assert "result" in body, body
    result: dict[str, Any] = body["result"]
    return result


@pytest.mark.integration
@pytest.mark.parametrize("bad", BAD_NAMES, ids=BAD_IDS)
async def test_mcp_refuses_a_bad_check_name(db: AsyncSession, bad: str) -> None:
    token = await _token(db)
    check = await _check(db)

    async with _mcp() as client:
        results = {
            "create_check": await _call(
                client,
                token,
                "create_check",
                {
                    "agent_id": str(check.agent_id),
                    "display_name": bad,
                    "check_type": "ping",
                    "target": "127.0.0.1",
                },
            ),
            "update_check": await _call(
                client,
                token,
                "update_check",
                {"check_id": str(check.id), "changes": {"display_name": bad}},
            ),
            "clone_check": await _call(
                client,
                token,
                "clone_check",
                {"check_id": str(check.id), "changes": {"display_name": bad}},
            ),
        }

    assert {k: r["isError"] for k, r in results.items()} == dict.fromkeys(
        results, True
    ), results
    assert all(
        "control characters" in r["content"][0]["text"] for r in results.values()
    ), results


# ── Web forms: a refused field is the form's 400, with the field and why ────


def _check_form(check: Check, **fields: str) -> dict[str, str]:
    return {
        "agent_id": str(check.agent_id),
        "check_type": check.check_type,
        "display_name": check.display_name,
        "target": check.target,
        "interval": "60",
        **fields,
    }


@pytest.mark.integration
@pytest.mark.parametrize("bad", BAD_NAMES, ids=BAD_IDS)
async def test_the_check_forms_refuse_a_bad_name(
    db: AsyncSession, web: AsyncClient, bad: str
) -> None:
    check = await _check(db)

    responses = {
        "create": await web.post(
            "/checks/create", data=_check_form(check, display_name=bad)
        ),
        "update": await web.post(
            f"/checks/{check.id}/update", data=_check_form(check, display_name=bad)
        ),
        "clone": await web.post(
            f"/checks/{check.id}/clone", data=_check_form(check, display_name=bad)
        ),
        "bulk create": await web.post(
            "/checks/create",
            data={
                "agent_id": str(check.agent_id),
                "check_type": "http-bulk",
                "bulk_item_url": "https://example.com",
                "bulk_item_name": bad,
            },
        ),
    }

    assert {k: r.status_code for k, r in responses.items()} == dict.fromkeys(
        responses, 400
    ), {k: r.text[:300] for k, r in responses.items()}
    unexplained = {
        k: r.text[:400] for k, r in responses.items() if REASON not in r.text
    }
    assert unexplained == {}
    await db.refresh(check)
    assert check.display_name != bad


@pytest.mark.integration
@pytest.mark.parametrize("bad", BAD_NAMES, ids=BAD_IDS)
async def test_the_alert_and_provider_forms_refuse_a_bad_name(
    db: AsyncSession, web: AsyncClient, bad: str
) -> None:
    alert = await _alert(db)
    provider = await _provider(db)
    provider_form = {
        "provider_type": "webhook",
        "friendly_name": bad,
        "config_post_url": HOOK,
    }

    responses = {
        "alert create": await web.post(
            "/alerts/create",
            data={"name": bad, "trigger_type": "status_change"},
        ),
        "alert update": await web.post(
            f"/alerts/{alert.id}/update", data={"name": bad}
        ),
        "provider create": await web.post(
            "/notification-providers/create", data=provider_form
        ),
        "provider update": await web.post(
            f"/notification-providers/{provider.id}/update", data=provider_form
        ),
    }

    assert {k: r.status_code for k, r in responses.items()} == dict.fromkeys(
        responses, 400
    ), {k: r.text[:300] for k, r in responses.items()}
    unexplained = {
        k: r.text[:400] for k, r in responses.items() if REASON not in r.text
    }
    assert unexplained == {}


# ── Every name the create path takes is found by its own search ─────────────


@pytest.mark.integration
@pytest.mark.parametrize("name", TRICKY_NAMES)
async def test_a_created_name_is_found_by_its_own_exact_search(
    db: AsyncSession, api: AsyncClient, name: str
) -> None:
    headers = await _bearer(db)
    agent = make_agent()
    db.add(agent)
    await db.flush()

    created = await api.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": name,
            "check_type": "ping",
            "target": "127.0.0.1",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    stored = api_body(created)["display_name"]

    found = await api.get(
        CHECKS,
        params={"agent_id": str(agent.id), "search": stored},
        headers=headers,
    )

    assert found.status_code == 200, found.text
    assert [c["display_name"] for c in api_body(found)["items"]] == [stored]


# ── A row stored before the refusal can still be edited ─────────────────────


@pytest.mark.integration
async def test_a_check_with_a_bad_stored_name_is_still_edited(
    db: AsyncSession, api: AsyncClient, web: AsyncClient
) -> None:
    check = await _check(db, display_name=STORED_BAD, interval_seconds=60)

    form = await web.post(
        f"/checks/{check.id}/update", data=_check_form(check, interval="120")
    )
    patched = await api.patch(
        f"{CHECKS}/{check.id}",
        json={"timeout_seconds": 7},
        headers=await _bearer(db),
    )

    assert form.status_code == 200, form.text[:300]
    assert patched.status_code == 200, patched.text
    await db.refresh(check)
    assert (check.display_name, check.interval_seconds, check.timeout_seconds) == (
        STORED_BAD,
        120,
        7,
    )


@pytest.mark.integration
async def test_an_alert_with_a_bad_stored_name_is_still_edited(
    db: AsyncSession, api: AsyncClient, web: AsyncClient
) -> None:
    alert = await _alert(db, name=STORED_BAD)

    form = await web.post(
        f"/alerts/{alert.id}/update",
        data={"name": STORED_BAD, "description": "from the form"},
    )
    patched = await api.patch(
        f"{ALERTS}/{alert.id}",
        json={"max_resends": 4},
        headers=await _bearer(db),
    )

    assert form.status_code == 200, form.text[:300]
    assert patched.status_code == 200, patched.text
    await db.refresh(alert)
    assert (alert.name, alert.description, alert.max_resends) == (
        STORED_BAD,
        "from the form",
        4,
    )


@pytest.mark.integration
async def test_a_provider_with_a_bad_stored_name_is_still_edited(
    db: AsyncSession, api: AsyncClient, web: AsyncClient
) -> None:
    provider = await _provider(db, friendly_name=STORED_BAD)

    form = await web.post(
        f"/notification-providers/{provider.id}/update",
        data={
            "friendly_name": STORED_BAD,
            "config_post_url": HOOK,
            "config_verify_ssl": "true",
            "is_enabled": "true",
        },
    )
    patched = await api.patch(
        f"{PROVIDERS}/{provider.id}",
        json={"rate_limit_count": 9},
        headers=await _bearer(db),
    )

    assert form.status_code == 200, form.text[:300]
    assert patched.status_code == 200, patched.text
    await db.refresh(provider)
    assert (provider.friendly_name, provider.config, provider.rate_limit_count) == (
        STORED_BAD,
        {"post_url": HOOK, "verify_ssl": True},
        9,
    )
