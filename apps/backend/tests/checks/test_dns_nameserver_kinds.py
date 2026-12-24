"""A DNS check's nameserver is an IP address: the only one an agent can ask.

A DNS-over-HTTPS URL needs what the agent does not carry, and a name, a `tls://` or an
`h3://` URL is no nameserver its resolver takes, so a check with one could be saved and
never pass. Every write refuses it, saying what to send, and quotes nothing of it (its
path can be an access token). A check stored with one is still read and edited.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.exceptions import ValidationException
from app.main import app
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

TOKEN = "f00dfacecafe1234"
DOH = f"https://192.0.2.53/{TOKEN}/dns-query"
UNUSABLE = {
    "doh": DOH,
    "doh-upper-case": f"HTTPS://192.0.2.53/{TOKEN}",
    "dot": f"tls://192.0.2.53/{TOKEN}",
    "h3": f"h3://192.0.2.53/{TOKEN}",
    "quic": f"quic://192.0.2.53/{TOKEN}",
    "http": f"http://192.0.2.53/{TOKEN}",
    "name": f"{TOKEN}.example.test",
    "address-and-port": "192.0.2.53:53",
}


def _dns(name: str = "dns", **fields: Any) -> CheckCreate:
    return CheckCreate(
        display_name=name, check_type="dns", target="example.com", **fields
    )


async def _agent(db: AsyncSession):
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent


async def _stored(db: AsyncSession, nameserver: str = DOH) -> Check:
    """A DNS check saved with `nameserver` before it was refused."""
    agent = await _agent(db)
    check = make_check(
        agent_id=agent.id,
        display_name="old-dns",
        check_type="dns",
        target="example.com",
        check_config={"record_type": "A", "nameserver": nameserver},
    )
    db.add(check)
    await db.flush()
    await db.refresh(check)
    return check


@pytest.mark.parametrize("nameserver", UNUSABLE.values(), ids=list(UNUSABLE))
async def test_a_new_check_with_a_nameserver_no_agent_can_ask_is_refused(
    db: AsyncSession, nameserver: str
) -> None:
    agent = await _agent(db)
    with pytest.raises(ValidationException) as refused:
        await CheckCoreService.create_check(db, agent.id, _dns(nameserver=nameserver))
    message = str(refused.value)
    assert "nameserver" in message.lower() and "IP address" in message
    assert TOKEN not in message
    if nameserver.lower().startswith("https:"):
        assert "DNS over HTTPS" in message


@pytest.mark.parametrize("nameserver", ["192.0.2.53", " 192.0.2.53 ", "2001:db8::53"])
async def test_an_address_is_taken(db: AsyncSession, nameserver: str) -> None:
    agent = await _agent(db)
    check = await CheckCoreService.create_check(
        db, agent.id, _dns(nameserver=nameserver)
    )
    assert check.nameserver == nameserver.strip()


async def test_an_edit_to_one_is_refused(db: AsyncSession) -> None:
    check = await _stored(db, "192.0.2.53")
    with pytest.raises(ValidationException, match="DNS over HTTPS"):
        await CheckCoreService.update_check(db, check.id, CheckUpdate(nameserver=DOH))


async def test_a_check_made_a_dns_one_is_held_to_it(db: AsyncSession) -> None:
    agent = await _agent(db)
    check = make_check(agent_id=agent.id, check_type="ping", target="192.0.2.10")
    db.add(check)
    await db.flush()
    with pytest.raises(ValidationException, match="DNS over HTTPS"):
        await CheckCoreService.update_check(
            db,
            check.id,
            CheckUpdate(check_type="dns", target="example.com", nameserver=DOH),
        )


async def test_a_clone_of_a_stored_one_is_refused(
    db: AsyncSession,
) -> None:
    source = await _stored(db)
    with pytest.raises(ValidationException, match="DNS over HTTPS"):
        await CheckCoreService.clone_check(
            db, source.id, source.agent_id, CheckUpdate(display_name="copy")
        )


async def test_a_stored_one_keeps_its_other_edits(db: AsyncSession) -> None:
    """The edit form sends the nameserver back as it is stored; a blocked address
    is no reason to refuse the edit either, as for a check's other addresses."""
    check = await _stored(db, f"https://10.0.0.53/{TOKEN}/dns-query")
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.update_setting(
        db, "security.block_private_networks", True
    )
    edited = await CheckCoreService.update_check(
        db,
        check.id,
        CheckUpdate(
            description="kept",
            nameserver=f"https://10.0.0.53/{TOKEN}/dns-query",
            interval_seconds=120,
        ),
    )
    assert (edited.description, edited.interval_seconds) == ("kept", 120)
    assert edited.nameserver == f"https://10.0.0.53/{TOKEN}/dns-query"
    assert (
        await CheckCoreService.update_check(
            db, check.id, CheckUpdate(nameserver="192.0.2.53")
        )
    ).nameserver == "192.0.2.53"


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    user = make_user(role="editor", username="dns-editor")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        client.cookies.set(settings.security.session_cookie_name, session)
        yield client


async def test_the_form_asks_for_an_address_and_opens_a_stored_check(
    db: AsyncSession, web: AsyncClient
) -> None:
    check = await _stored(db)
    page = await web.get(app.url_path_for("checks.edit", check_id=str(check.id)))
    assert page.status_code == 200, page.text[:300]
    assert "IP address of the DNS server" in page.text
