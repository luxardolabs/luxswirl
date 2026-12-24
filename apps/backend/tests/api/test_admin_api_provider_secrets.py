"""An answer of the admin API holds no provider secret, and an edit that sends a
hidden one back keeps the stored one, but never sends it somewhere else."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.provider_config_mask import shown_provider_config, with_stored_secrets
from app.core.rate_limit import limiter
from app.main import app
from app.models.notification_provider_model import NotificationProvider
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

PROVIDERS = "/api/v1/admin/notification-providers"
MARK = "s3cret-mark"
EMAIL = {
    "hostname": "smtp.example.test",
    "port": 587,
    "security": "starttls",
    "username": f"user-{MARK}",
    "password": f"pw-{MARK}",
    "from_email": "alerts@example.test",
    "to_email": "ops@example.test",
}
HOOK = {
    "post_url": f"https://hooks.example.test/services/{MARK}",
    "additional_headers": {"X-Key": f"key-{MARK}"},
    "timeout": 10,
}


@pytest_asyncio.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://test") as c:
        yield c


async def _editor(db: AsyncSession) -> dict[str, str]:
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=["*"])
    )
    return {"Authorization": f"Bearer {token}"}


async def _made(
    db: AsyncSession, client: AsyncClient, kind: str, config: dict[str, Any]
) -> tuple[dict[str, str], str, dict[str, Any]]:
    headers = await _editor(db)
    body = {"provider_type": kind, "friendly_name": "p", "config": config}
    made = await client.post(PROVIDERS, json=body, headers=headers)
    assert made.status_code == 201, made.text
    assert MARK not in made.text
    return headers, api_body(made)["id"], api_body(made)["config"]


async def _stored(db: AsyncSession, provider_id: str) -> dict[str, Any]:
    row = await db.get(NotificationProvider, provider_id, populate_existing=True)
    assert row is not None
    return dict(row.config)


@pytest.mark.parametrize(("kind", "config"), [("email", EMAIL), ("webhook", HOOK)])
async def test_a_config_read_edited_and_sent_back_keeps_its_secrets(
    db: AsyncSession, client: AsyncClient, kind: str, config: dict[str, Any]
) -> None:
    headers, pid, shown = await _made(db, client, kind, config)
    before = await _stored(db, pid)
    edit = {"to_email": "new@example.test"} if kind == "email" else {"timeout": 20}

    changed = await client.patch(
        f"{PROVIDERS}/{pid}", json={"config": {**shown, **edit}}, headers=headers
    )
    listed = await client.get(PROVIDERS, headers=headers)

    assert changed.status_code == 200, changed.text
    assert MARK not in changed.text + listed.text
    assert await _stored(db, pid) == {**before, **edit}


@pytest.mark.parametrize(
    ("kind", "config", "edit"),
    [
        ("email", EMAIL, {"hostname": "smtp.elsewhere.test"}),
        ("email", EMAIL, {"port": 2525}),
        ("email", EMAIL, {"security": "none"}),
        ("webhook", HOOK, {"post_url": "https://elsewhere.test/hook"}),
    ],
)
async def test_a_kept_secret_is_never_sent_somewhere_else(
    db: AsyncSession,
    client: AsyncClient,
    kind: str,
    config: dict[str, Any],
    edit: dict[str, Any],
) -> None:
    headers, pid, shown = await _made(db, client, kind, config)
    before = await _stored(db, pid)

    refused = await client.patch(
        f"{PROVIDERS}/{pid}", json={"config": {**shown, **edit}}, headers=headers
    )
    whole = await client.patch(
        f"{PROVIDERS}/{pid}", json={"config": {**config, **edit}}, headers=headers
    )

    assert refused.status_code == 422, refused.text
    assert "in full" in refused.text and MARK not in refused.text
    assert whole.status_code == 200, whole.text
    assert await _stored(db, pid) == {**before, **edit}


@pytest.mark.parametrize(
    ("kind", "config"),
    [
        ("email", {**EMAIL, "password": "***"}),
        ("webhook", {"post_url": "https://hooks.example.test/***"}),
        ("webhook", {**HOOK, "additional_headers": {"X-Key": "***"}}),
    ],
)
async def test_a_new_provider_with_a_hidden_value_is_refused(
    db: AsyncSession, client: AsyncClient, kind: str, config: dict[str, Any]
) -> None:
    resp = await client.post(
        PROVIDERS,
        json={"provider_type": kind, "friendly_name": "p", "config": config},
        headers=await _editor(db),
    )

    assert resp.status_code == 422, resp.text
    assert "is hidden here" in resp.text


def test_a_url_with_no_path_is_shown_whole() -> None:
    config = {"post_url": "https://hooks.example.test"}

    assert shown_provider_config(config) == config


def test_a_secret_left_out_is_dropped_and_a_new_one_taken() -> None:
    sent = {**shown_provider_config(EMAIL), "password": "another"}
    del sent["username"]

    whole = {**EMAIL, "password": "another"}
    del whole["username"]
    assert with_stored_secrets(sent, EMAIL) == (whole, [])


def test_a_blank_value_is_shown_blank() -> None:
    config = {**EMAIL, "username": "", "password": ""}

    assert shown_provider_config(config)["password"] == ""
    assert with_stored_secrets(shown_provider_config(config), config) == (config, [])
