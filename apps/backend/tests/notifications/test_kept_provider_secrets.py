"""A hidden provider secret sent back is kept only as it was protected, and never
stored as its mask. Each case stands beside one that must be taken."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.request_helpers import reset_trusted_networks_cache
from app.main import app
from app.models.agent_model import Agent
from app.models.notification_provider_model import NotificationProvider
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PROVIDERS = "/api/v1/admin/notification-providers"
MARK = "fake-mark"
EMAIL: dict[str, Any] = {
    "hostname": "smtp.example.test",
    "port": 587,
    "security": "starttls",
    "username": f"user-{MARK}",
    "password": f"pw-{MARK}",
    "from_email": "alerts@example.test",
    "to_email": "ops@example.test",
}
HOOK: dict[str, Any] = {
    "post_url": f"https://hooks.example.test/services/{MARK}",
    "additional_headers": {"X-Key": f"key-{MARK}"},
}


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://test") as c:
        yield c


async def _made(
    db: AsyncSession, client: AsyncClient, kind: str, config: dict[str, Any]
) -> tuple[dict[str, str], str, dict[str, Any]]:
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=["*"])
    )
    headers = {"Authorization": f"Bearer {token}"}
    body = {"provider_type": kind, "friendly_name": "p", "config": config}
    made = await client.post(PROVIDERS, json=body, headers=headers)
    assert made.status_code == 201, made.text
    return headers, api_body(made)["id"], api_body(made)["config"]


async def _patch(
    client: AsyncClient, headers: dict[str, str], pid: str, config: dict[str, Any]
) -> Response:
    return await client.patch(
        f"{PROVIDERS}/{pid}", json={"config": config}, headers=headers
    )


async def _stored(db: AsyncSession, pid: str) -> dict[str, Any]:
    row = await db.get(NotificationProvider, pid, populate_existing=True)
    assert row is not None
    return dict(row.config)


TLS_OFF = [
    ("email", EMAIL, {"ignore_tls_error": True}),
    ("webhook", HOOK, {"verify_ssl": False}),
    (
        "homeassistant",
        {"post_url": f"https://ha.example.test/api/webhook/{MARK}"},
        {"verify_ssl": False},
    ),
]


@pytest.mark.parametrize(("kind", "config", "edit"), TLS_OFF)
async def test_tls_checking_is_not_turned_off_for_a_kept_secret(
    db: AsyncSession,
    client: AsyncClient,
    kind: str,
    config: dict[str, Any],
    edit: dict[str, Any],
) -> None:
    headers, pid, shown = await _made(db, client, kind, config)

    refused = await _patch(client, headers, pid, {**shown, **edit})

    assert refused.status_code == 422, await _stored(db, pid)


@pytest.mark.parametrize(("kind", "config", "edit"), TLS_OFF)
async def test_control_tls_checking_is_turned_off_with_every_secret_sent(
    db: AsyncSession,
    client: AsyncClient,
    kind: str,
    config: dict[str, Any],
    edit: dict[str, Any],
) -> None:
    headers, pid, _ = await _made(db, client, kind, config)

    assert (await _patch(client, headers, pid, {**config, **edit})).status_code == 200


@pytest.mark.parametrize(
    "url",
    [
        "https://hooks.example.test/",
        "https://hooks.example.test",  # control
        "https://hooks.example.test/x",  # control
    ],
)
async def test_an_answer_sent_back_as_it_came_is_taken(
    db: AsyncSession, client: AsyncClient, url: str
) -> None:
    headers, pid, shown = await _made(db, client, "webhook", {**HOOK, "post_url": url})
    before = await _stored(db, pid)

    same = await _patch(client, headers, pid, shown)

    assert same.status_code == 200, same.text
    assert await _stored(db, pid) == before


@pytest.mark.parametrize(
    "edit",
    [
        {"security": "starttls"},
        {"port": 587.0},
        {"port": "587"},  # control
    ],
)
async def test_a_destination_said_another_way_is_the_same_one(
    db: AsyncSession, client: AsyncClient, edit: dict[str, Any]
) -> None:
    config = {key: value for key, value in EMAIL.items() if key != "security"}
    headers, pid, shown = await _made(db, client, "email", config)

    same = await _patch(client, headers, pid, {**shown, **edit})

    assert same.status_code == 200, same.text


@pytest.mark.parametrize(
    "sent",
    [
        '{"X-Key": "***"}',
        {"X-Key": "***"},  # control
    ],
)
async def test_the_mask_is_never_stored_as_a_header(
    db: AsyncSession, client: AsyncClient, sent: object
) -> None:
    headers, pid, shown = await _made(db, client, "webhook", HOOK)

    refused = await _patch(client, headers, pid, {**shown, "additional_headers": sent})

    assert refused.status_code == 422, await _stored(db, pid)


@pytest.mark.parametrize(
    "forwarded",
    [
        "::ffff:203.0.113.9",
        "203.0.113.9",  # control
    ],
)
async def test_an_ipv4_agent_behind_a_dual_stack_proxy_has_its_ipv4_address(
    db: AsyncSession,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    forwarded: str,
) -> None:
    monkeypatch.setattr(settings.security, "trusted_proxy_networks", ["192.0.2.1/32"])
    reset_trusted_networks_cache()
    agent = make_agent(approval_status="pending")
    db.add(agent)
    await db.flush()
    _, key = await AgentCoreService.approve_agent(db, agent.id, actor_is_admin=True)
    proxy = ASGITransport(
        app=app, raise_app_exceptions=False, client=("192.0.2.1", 4000)
    )
    async with AsyncClient(transport=proxy, base_url="https://test") as c:
        beat = await c.post(
            "/api/v1/agent/heartbeat",
            json={
                "agent_id": str(agent.id),
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers={"Authorization": f"Bearer {key}", "X-Forwarded-For": forwarded},
        )
    reset_trusted_networks_cache()

    assert beat.status_code == 200, beat.text
    stored = await db.scalar(select(Agent.ip_address).where(Agent.id == agent.id))
    assert stored == "203.0.113.9"


@pytest.mark.parametrize(
    ("kind", "config"),
    [
        ("email", {**EMAIL, "hostname": f"smtps://u:{MARK}@smtp.example.test"}),
        ("webhook", {"post_url": f"https://u:{MARK}@h.example.test"}),  # control
    ],
)
async def test_a_credential_in_an_address_is_hidden(
    db: AsyncSession, client: AsyncClient, kind: str, config: dict[str, Any]
) -> None:
    _, _, shown = await _made(db, client, kind, config)

    assert MARK not in str(shown)


@pytest.mark.parametrize(
    ("sent", "status"),
    [
        ({"Host": "attacker.test"}, 422),
        ({"hOST ": "attacker.test"}, 422),
        ('{"Host": "attacker.test"}', 422),
        ({"Host": "Hooks.example.test"}, 200),  # the URL's own
        ({"X-Other": "1"}, 200),  # control
    ],
)
async def test_a_kept_url_is_not_sent_to_another_virtual_host(
    db: AsyncSession, client: AsyncClient, sent: object, status: int
) -> None:
    headers, pid, shown = await _made(
        db, client, "webhook", {"post_url": HOOK["post_url"]}
    )

    changed = await _patch(client, headers, pid, {**shown, "additional_headers": sent})

    assert changed.status_code == status, changed.text
    assert ("additional_headers" in await _stored(db, pid)) is (status == 200)


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("https://hooks.example.test/***?a=1", 422),
        ("https://hooks.example.test/***/", 422),
        ("http://hooks.example.test/***", 422),
        ("https://hooks.example.test/***", 200),  # control
    ],
)
async def test_the_mask_is_never_stored_in_a_url(
    db: AsyncSession, client: AsyncClient, url: str, status: int
) -> None:
    headers, pid, _ = await _made(db, client, "webhook", {"post_url": HOOK["post_url"]})
    before = await _stored(db, pid)

    resp = await _patch(client, headers, pid, {"post_url": url})

    assert resp.status_code == status, resp.text
    assert await _stored(db, pid) == before


async def test_empty_headers_hold_nothing_back(
    db: AsyncSession, client: AsyncClient
) -> None:
    headers, pid, shown = await _made(
        db, client, "webhook", {**HOOK, "additional_headers": {}}
    )
    moved = {**shown, "post_url": "https://new.example.test/hook"}

    resp = await _patch(client, headers, pid, moved)

    assert resp.status_code == 200, resp.text
    assert await _stored(db, pid) == moved


async def test_headers_saved_before_the_rules_do_not_stop_an_edit(
    db: AsyncSession, client: AsyncClient
) -> None:
    """A stored Content-Length is left out of each send, and of what is kept."""
    headers, pid, shown = await _made(db, client, "webhook", HOOK)
    row = await db.get(NotificationProvider, pid)
    assert row is not None
    row.config = {
        **HOOK,
        "additional_headers": {**HOOK["additional_headers"], "Content-Length": "5"},
    }
    await db.flush()

    resp = await _patch(client, headers, pid, {**shown, "timeout": 20})

    assert resp.status_code == 200, resp.text
    assert await _stored(db, pid) == {**HOOK, "timeout": 20}
