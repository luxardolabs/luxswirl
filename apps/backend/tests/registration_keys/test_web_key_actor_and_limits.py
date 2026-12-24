"""The Registration Keys page records who acted, holds the admin API's text
limits, and says what it did to a key it keeps."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.models.registration_key_model import RegistrationKey
from app.schemas.registration_key_schema import (
    RegistrationKeyCreate,
    RegistrationKeyRevoke,
)
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from fixtures.factories import make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="admin", username="ops-admin")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set(settings.security.session_cookie_name, session)
        yield c


async def _key(db: AsyncSession) -> RegistrationKey | None:
    key: RegistrationKey | None = await db.scalar(
        select(RegistrationKey).execution_options(populate_existing=True)
    )
    return key


async def test_a_key_records_who_made_and_who_revoked_it(
    db: AsyncSession, web: AsyncClient
) -> None:
    made = await web.post("/registration-keys/create", data={"name": "prod"})
    key = await _key(db)
    assert key is not None, made.text
    assert key.created_by == "ops-admin"

    await web.post(f"/registration-keys/{key.id}/revoke", data={"reason": "leaked"})
    key = await _key(db)
    assert key is not None
    assert (key.revoked_by, key.revoked_reason) == ("ops-admin", "leaked")


async def test_a_delete_revokes_the_key_records_who_and_says_so(
    db: AsyncSession, web: AsyncClient
) -> None:
    made, _ = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="prod"), created_by="tests"
    )

    answer = await web.delete(f"/registration-keys/{made.id}")

    key = await _key(db)
    assert key is not None
    assert (key.revoked_by, key.revoked_reason) == ("ops-admin", "Deleted by admin")
    assert "revoked" in answer.headers["hx-trigger"]
    assert "deleted" not in answer.headers["hx-trigger"]


async def test_a_revoked_key_is_shown_as_kept_with_nothing_to_delete(
    db: AsyncSession, web: AsyncClient
) -> None:
    made, _ = await RegistrationKeyCoreService.create_key(
        db, RegistrationKeyCreate(name="prod"), created_by="tests"
    )
    await RegistrationKeyCoreService.revoke_key(
        db, made.id, RegistrationKeyRevoke(reason="leaked"), revoked_by="sec"
    )

    page = await web.get("/settings/registration-keys?is_enabled=false")
    assert f'id="key-{made.id}"' in page.text
    assert "Delete Permanently" not in page.text
    assert f"/registration-keys/{made.id}" not in page.text
    assert "kept on record" in page.text

    # A page drawn before the revoke still holds the button.
    answer = await web.delete(f"/registration-keys/{made.id}")
    key = await _key(db)
    assert key is not None
    assert (key.revoked_by, key.revoked_reason) == ("sec", "leaked")
    assert "deleted" not in answer.headers["hx-trigger"]


@pytest.mark.parametrize(
    "form",
    [
        {"name": "a\u202eb"},
        {"name": "a\nb"},
        {"name": "ok", "description": "n" * 1001},
        {"name": "ok", "description": "a\x1bb"},
    ],
    ids=["bidi-name", "two-line-name", "long-notes", "escape-in-notes"],
)
async def test_the_form_holds_the_admin_apis_text_limits(
    db: AsyncSession, web: AsyncClient, form: dict[str, str]
) -> None:
    answer = await web.post("/registration-keys/create", data=form)
    assert answer.status_code == 400, answer.text[:300]
    assert await _key(db) is None


async def test_notes_may_span_lines(db: AsyncSession, web: AsyncClient) -> None:
    await web.post(
        "/registration-keys/create", data={"name": "ok", "description": "a\r\nb"}
    )
    key = await _key(db)
    assert key is not None
    assert key.description == "a\r\nb"
