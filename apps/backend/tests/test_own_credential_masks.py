"""Every credential LuxSwirl itself issues is known by its prefix, and masked in the
log, in the MCP audit and in what a viewer reads."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from app.core.agent_key import new_agent_key
from app.core.heartbeat_group_key import new_group_key
from app.core.heartbeat_token import new_heartbeat_token
from app.core.logging_config import JsonFormatter
from app.main import app
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_schema import CheckUpdate
from app.services.core.admin_bootstrap_core_service import AdminBootstrapCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.mcp_audit_core_service import masked_arguments
from app.services.core.registration_key_core_service import RegistrationKeyCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.credential_mask import mask_credentials
from app.shared.log_redaction import scrub, scrub_text
from app.shared.own_credential import (
    AGENT_KEY_PREFIX,
    API_TOKEN_PREFIX,
    METRICS_TOKEN_PREFIX,
    OWN_CREDENTIAL_PREFIXES,
    RECOVERY_SECRET_PREFIX,
    REGISTRATION_KEY_PREFIX,
    mask_own_credentials,
)
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_user
from fixtures.mcp_wire import user_with_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession


def _audited(text: str) -> str:
    return str(masked_arguments({"note": text})["note"])


async def _issued(db: AsyncSession) -> list[str]:
    """One of each credential, as its own maker makes it; the last a recovery password,
    which is typed at the sign-in and has its own form."""
    user = make_user()
    db.add(user)
    await db.flush()
    await SettingsCoreService.ensure_default_settings(db)
    _, token = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name="t", scopes=["*"])
    )
    _, secret = await AgentCoreService.register_agent(
        db, hostname="h", ip_address="192.0.2.1", version="1", tags=None
    )
    login = user.username
    return [
        token,
        new_heartbeat_token(),
        new_group_key(),
        new_agent_key(),
        RegistrationKeyCoreService.generate_key(),
        await SettingsCoreService.generate_metrics_token(db),
        secret,
        await AdminBootstrapCoreService().reset_password(db, login),
    ]


MASKS: list[Callable[[str], str]] = [scrub_text, mask_credentials, _audited]


@pytest.mark.parametrize("mask", MASKS, ids=["log", "shown", "audit"])
@pytest.mark.parametrize("prefix", OWN_CREDENTIAL_PREFIXES)
@pytest.mark.parametrize("before", ["key ", "", "a%3D", "sent=", "(", "x_"])
def test_every_prefix_is_masked_wherever_it_sits(
    mask: Callable[[str], str], prefix: str, before: str
) -> None:
    secret = "aB3-_9" * 6 if prefix == API_TOKEN_PREFIX else "0fb3" * 12
    masked = mask(f"{before}{prefix}{secret} was typed here")
    assert secret not in masked and secret[:4] not in masked
    assert "*** was typed here" in masked


@pytest.mark.parametrize("mask", MASKS, ids=["log", "shown", "audit"])
@pytest.mark.parametrize(
    "text", ["lsw_docs and luxswirl_agent", "luxswirl_check_up", "luxswirl_server"]
)
def test_an_ordinary_name_is_not(mask: Callable[[str], str], text: str) -> None:
    assert mask(text) == text


@pytest.mark.parametrize("mask", MASKS, ids=["log", "shown", "audit"])
@pytest.mark.parametrize(
    "text",
    [
        "SELECT count(*) FROM luxswirl_metrics_daily",
        "SELECT 1 FROM luxswirl_metrics_20261224",
        "the host luxswirl_metrics_api answers",
        "see lsw_platform_documentation",
        "see lsw_release-notes-2026-12-24",
        "luxswirl_metrics_aggregated_by_region_and_by_agent_every_hour",
        "recovery-procedure-for-the-database",
    ],
)
def test_an_ordinary_name_after_a_prefix_is_not(
    mask: Callable[[str], str], text: str
) -> None:
    assert mask(text) == text


@pytest.mark.parametrize("mask", MASKS, ids=["log", "shown", "audit"])
@pytest.mark.parametrize(
    "cut",
    [
        # The first 16 characters of what each holds, or more.
        METRICS_TOKEN_PREFIX + "0f" * 8,
        METRICS_TOKEN_PREFIX + "0f" * 20 + "...",
        API_TOKEN_PREFIX + "x7Rk-_q2LmZ09aTe",
        API_TOKEN_PREFIX + "x7Rk-_q2LmZ09aTe" * 2,
        # An agent key, a registration key and a recovery secret, at any length.
        AGENT_KEY_PREFIX + "0f",
        REGISTRATION_KEY_PREFIX + "0f",
        RECOVERY_SECRET_PREFIX + "0f",
    ],
)
def test_a_credential_cut_short_is_masked(mask: Callable[[str], str], cut: str) -> None:
    assert mask(f"key {cut}") == "key ***" + ("..." if cut.endswith("...") else "")


@pytest.mark.parametrize("mask", MASKS, ids=["log", "shown", "audit"])
def test_every_token_of_a_full_length_is_masked(mask: Callable[[str], str]) -> None:
    """Whatever its 43 characters are: one in 4.5 billion holds no capital."""
    for body in ("a" * 43, "_" * 43, "0" * 43, "-aB3" * 10 + "xyz"):
        assert mask(f"key {API_TOKEN_PREFIX}{body}") == "key ***"


@pytest.mark.parametrize("prefix", [*OWN_CREDENTIAL_PREFIXES, "recovery-"])
def test_a_long_run_of_a_prefix_is_read_once(prefix: str) -> None:
    """The mask runs on the event loop over text a viewer can send."""
    for text in (prefix * 40_000, f"{prefix}0f " * 40_000, prefix + "a" * 400_000):
        started = time.perf_counter()
        mask_own_credentials(text)
        assert time.perf_counter() - started < 2


@pytest.mark.integration
async def test_what_each_maker_issues_is_masked(db: AsyncSession) -> None:
    """Whole, on its own and inside a longer text, in all three masks."""
    for credential in await _issued(db):
        for mask in MASKS:
            assert mask(f"sent {credential}, refused") == "sent ***, refused"
            assert credential not in mask(f"https://a.test/x%3D{credential}/x")


@pytest.mark.integration
async def test_what_each_maker_issues_is_known(db: AsyncSession) -> None:
    issued = (await _issued(db))[:-1]
    known = [
        next(p for p in OWN_CREDENTIAL_PREFIXES if credential.startswith(p))
        for credential in issued
    ]
    assert sorted(known) == sorted(OWN_CREDENTIAL_PREFIXES)


@pytest.mark.integration
async def test_a_viewer_reads_none_in_a_description(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    key = new_agent_key()
    check = make_check(agent_id=agent.id, description=f"key {key}")
    db.add(check)
    _, token = await user_with_token(db, "viewer", ["*"])
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        resp = await client.get(
            f"/api/v1/admin/checks/{check.id}",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200, resp.text[:300]
    assert key not in resp.text
    assert api_body(resp)["description"] == "key ***"


@pytest.fixture
def check_info() -> Iterator[None]:
    """LOG_MODULE_LEVELS turning the check service's logger up to INFO."""
    log = logging.getLogger("luxswirl.services.check")
    level = log.level
    log.setLevel(logging.INFO)
    yield
    log.setLevel(level)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("query", "SELECT 1 FROM t WHERE token = 's3cr3t-tok'"),
        ("connection_string", "postgresql://m@203.0.113.5/app?passwd=s3cr3t-tok"),
    ],
)
async def test_a_check_edit_logs_the_fields_it_changed_and_no_value(
    db: AsyncSession,
    check_info: None,
    app_logs: list[logging.LogRecord],
    field: str,
    value: str,
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    config: dict[str, Any] = {
        "connection_string": "postgresql://m@203.0.113.5/app",
        "query": "SELECT 1",
    }
    check = make_check(
        id=uuid4(),
        agent_id=agent.id,
        check_type="postgres",
        target="203.0.113.5",
        check_config=config,
    )
    db.add(check)
    await db.flush()
    await CheckCoreService.update_check(
        db, check.id, CheckUpdate.model_validate({field: value})
    )
    formatter = JsonFormatter("test", "0", "test", scrub)
    lines = [formatter.format(record) for record in app_logs]
    assert not [line for line in lines if "s3cr3t-tok" in line or "SELECT 1" in line]
    assert [r for r in app_logs if getattr(r, "config_fields", None) == [field]]
