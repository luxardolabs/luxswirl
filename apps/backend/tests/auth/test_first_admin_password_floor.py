"""The first admin's 12-character floor holds for the form that is hashed.

The bootstrap counts the password as typed against MIN_PASSWORD_LENGTH (12) and
the hasher hashes its NFC form, which a password typed decomposed shortens; the
app's policy hook counts that form too, so neither the seed nor /setup makes a
first admin whose stored password is shorter than 12 characters.
"""

from __future__ import annotations

import unicodedata
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from app.core.rate_limit import limiter
from app.main import app
from app.models.user_model import User
from app.services.core import admin_bootstrap_core_service as bootstrap_module
from app.services.core.admin_bootstrap_core_service import (
    AdminBootstrapCoreService,
    BootstrapOutcome,
)
from app.services.core.password_core_service import PasswordCoreService
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# 8 characters as hashed (NFC), 12 as typed (NFD): every class, not common.
SHORT_NFC = "Ab1!éééé"
SHORT_TYPED = unicodedata.normalize("NFD", SHORT_NFC)
# 12 characters in both forms.
LONG_NFC = "Ab1!ééééwxyz"


@pytest.fixture(autouse=True)
def token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "admin-setup-token"
    monkeypatch.setattr(bootstrap_module, "SETUP_TOKEN_FILE", path)
    for name in ("INITIAL_ADMIN_USERNAME", "INITIAL_ADMIN_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"{name}_FILE", raising=False)
    return path


@pytest_asyncio.fixture
async def client(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://test"
        ) as c:
            yield c
    finally:
        limiter.reset()


def test_the_shapes() -> None:
    assert len(SHORT_TYPED) == 12
    assert len(unicodedata.normalize("NFC", SHORT_TYPED)) == 8


async def test_a_seed_typed_decomposed_to_8_characters_is_refused(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", SHORT_TYPED)

    result = await AdminBootstrapCoreService().bootstrap(db)

    admin = await db.scalar(select(User).where(User.username == "admin"))
    if admin is not None:
        # What was stored is the 8-character NFC string itself.
        assert PasswordCoreService.verify_password(SHORT_NFC, admin.password_hash)
    assert result.outcome is BootstrapOutcome.SEED_REJECTED


async def test_a_seed_of_8_composed_characters_is_refused(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", SHORT_NFC)

    result = await AdminBootstrapCoreService().bootstrap(db)

    assert result.outcome is BootstrapOutcome.SEED_REJECTED


async def test_a_seed_of_12_characters_is_seeded(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", LONG_NFC)

    result = await AdminBootstrapCoreService().bootstrap(db)

    assert result.outcome is BootstrapOutcome.SEEDED


async def _setup(client: AsyncClient, db: AsyncSession, password: str) -> int:
    token = (await AdminBootstrapCoreService().bootstrap(db)).setup_token
    assert token
    r = await client.post(
        "/setup",
        data={
            "token": token,
            "login": "owner",
            "password": password,
            "password_confirm": password,
        },
    )
    return r.status_code


async def test_setup_typed_decomposed_to_8_characters_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    status = await _setup(client, db, SHORT_TYPED)
    assert status == 400


async def test_setup_of_8_composed_characters_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    status = await _setup(client, db, SHORT_NFC)
    assert status == 400
