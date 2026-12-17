"""A stored kind this release does not know (one a later release added, read
after a rollback) reads as no kind: it never breaks a read."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.shared.check_error import CheckFailureKind
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CHECKS = "/api/v1/admin/checks"
SECRET_PATH = "tenant-7f3a-private-path"
TARGET_TEXT = f"PostgreSQL error: relation {SECRET_PATH} does not exist"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _token(db: AsyncSession, role: str) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _check(db: AsyncSession, rows: list[dict]):
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        check_type="postgres",
        target="postgresql://u:p@db.example.net:5432/app",
    )
    db.add(check)
    await db.flush()
    minute = utc_now().replace(second=0, microsecond=0) - timedelta(minutes=3)
    made = []
    for i, row in enumerate(rows):
        result = make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=minute + timedelta(seconds=i),
            **row,
        )
        db.add(result)
        made.append(result)
    await db.flush()
    return check, made


# ── a stored kind the server does not know ─────────────────────────────────


async def _with_unknown_kind(db: AsyncSession):
    check, made = await _check(
        db,
        [
            {
                "success": False,
                "error": "refused",
                "error_kind": CheckFailureKind.CONNECTION_REFUSED.value,
            }
        ],
    )
    await db.execute(
        text("UPDATE check_results SET error_kind = 'brand_new_kind' WHERE id = :id"),
        {"id": made[0].id},
    )
    check_id = check.id
    db.expire(made[0])
    return check_id


@pytest.mark.integration
async def test_unknown_stored_kind_does_not_break_admin_results(
    db: AsyncSession, client: AsyncClient
) -> None:
    """One row whose `error_kind` holds a kind outside the vocabulary."""
    check_id = await _with_unknown_kind(db)
    headers = await _token(db, "viewer")

    results = await client.get(f"{CHECKS}/{check_id}/results", headers=headers)

    assert results.status_code == 200, results.text


@pytest.mark.integration
async def test_unknown_stored_kind_does_not_break_summary(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id = await _with_unknown_kind(db)
    headers = await _token(db, "editor")

    summary = await client.get(
        f"{CHECKS}/{check_id}/summary", params={"hours": 1}, headers=headers
    )

    assert summary.status_code == 200, summary.text


@pytest.mark.integration
async def test_unknown_stored_kind_does_not_break_the_panel(
    db: AsyncSession, client: AsyncClient
) -> None:
    check_id = await _with_unknown_kind(db)
    user = make_user(role="viewer")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    client.cookies.set(settings.security.session_cookie_name, session)

    panel = await client.get(f"/check/{check_id}")

    assert panel.status_code == 200, panel.text[:500]


@pytest.mark.integration
async def test_control_known_kind_reads_fine(
    db: AsyncSession, client: AsyncClient
) -> None:
    check, _ = await _check(
        db,
        [
            {
                "success": False,
                "error": "refused",
                "error_kind": CheckFailureKind.CONNECTION_REFUSED.value,
            }
        ],
    )
    headers = await _token(db, "viewer")

    results = await client.get(f"{CHECKS}/{check.id}/results", headers=headers)

    assert results.status_code == 200, results.text
    assert api_body(results)["items"][0]["error"] == "Connection refused"


# ── a success that carries a retried attempt's error ───────────────────────


@pytest.mark.integration
async def test_control_kinded_failures_alone_hide_target_text(
    db: AsyncSession, client: AsyncClient
) -> None:
    check, _ = await _check(
        db,
        [
            {
                "success": False,
                "error": TARGET_TEXT,
                "error_kind": CheckFailureKind.DATABASE_ERROR.value,
            },
            {"success": True, "error": None, "error_kind": None},
        ],
    )
    headers = await _token(db, "viewer")

    results = await client.get(f"{CHECKS}/{check.id}/results", headers=headers)
    history = await client.get(
        f"{CHECKS}/{check.id}/history", params={"hours": 1}, headers=headers
    )

    assert SECRET_PATH not in results.text
    assert SECRET_PATH not in history.text
