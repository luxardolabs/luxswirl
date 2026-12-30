"""No secret an admin-only tool takes or makes is kept or repeated.

A password, a registration key, the metrics token and a secret setting's value are
searched for, as the literal text, in every audit row, every log record of every
logger at DEBUG, and (for one that was sent) the answer. One that is made is in the
answer that makes it and nowhere again.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from app.core.library_log import hold_library_lines
from app.models.mcp_tool_call_model import MCPToolCall
from app.services.core.mcp_audit_core_service import masked_arguments
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

GOOD = "Zq7-Marmalade-Owl"
WEAK = "zqmarmaladeowl"
KEY = "luxswirl_rk_" + "5e1f" * 8


class _Everything(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # Read as it is written: a message formatted later could have changed.
        self.lines.append(
            f"{record.getMessage()} {record.__dict__} "
            f"{logging.Formatter().format(record)}"
        )


@pytest.fixture
def every_log() -> Iterator[list[str]]:
    """Every record any logger makes during the test, the MCP library's included,
    before the log redactor sees it."""
    handler = _Everything()
    loggers = [logging.getLogger(), logging.getLogger("luxswirl")]
    levels = [log.level for log in loggers]
    for log in loggers:
        log.setLevel(logging.DEBUG)
        log.addHandler(handler)
    hold_library_lines()
    try:
        yield handler.lines
    finally:
        for log, level in zip(loggers, levels, strict=True):
            log.setLevel(level)
            log.removeHandler(handler)


async def _audit(db: AsyncSession) -> list[MCPToolCall]:
    db.expire_all()
    return list((await db.scalars(select(MCPToolCall))).all())


async def _assert_kept_nowhere(db: AsyncSession, logs: list[str], secret: str) -> None:
    rows = await _audit(db)
    kept = [(r.tool_name, r.arguments, r.error_message, r.user_agent) for r in rows]
    assert secret not in str(kept), kept
    assert logs, "nothing was logged, so nothing was proved"
    leaked = [line for line in logs if secret in line]
    assert leaked == []


@pytest.fixture
async def admin(db: AsyncSession) -> str:
    await SettingsCoreService.ensure_default_settings(db)
    return (await user_with_token(db, "admin", ["*"], username="the-admin"))[1]


# ── A secret that is sent ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "arguments", "secret"),
    [
        ("create_user", {"username": "ada", "password": GOOD}, GOOD),
        ("create_user", {"username": "ada", "password": WEAK}, WEAK),
        ("create_user", {"username": "the-admin", "password": GOOD}, GOOD),
        ("create_user", {"username": "a b", "password": GOOD}, GOOD),
        ("create_user", {"username": "ada", "password": GOOD, "x": 1}, GOOD),
        ("create_user", {"username": "ada", "password": GOOD + "x" * 100}, GOOD),
        ("create_user", {"username": "ada", "password": [GOOD]}, GOOD),
        ("create_user", {"username": "ada", "password": 4815162342}, "4815162342"),
        ("update_user", {"user_id": str(uuid4()), "changes": {"password": GOOD}}, GOOD),
        ("reset_user_password", {"new_password": GOOD}, GOOD),
        ("reset_user_password", {"user_id": "self", "new_password": GOOD}, GOOD),
        ("reset_user_password", {"user_id": "self", "new_password": WEAK}, WEAK),
        (
            "reset_user_password",
            {"user_id": "self", "new_password": 4815162342},
            "4815162342",
        ),
        (
            "reset_user_password",
            {"user_id": str(uuid4()), "new_password": GOOD},
            GOOD,
        ),
        ("set_setting", {"setting": "metrics.bearer_token", "value": GOOD}, GOOD),
        ("set_setting", {"setting": "metrics.bearer_token", "value": [GOOD]}, GOOD),
        ("set_setting", {"setting": "metrics.bearer_tokn", "value": GOOD}, GOOD),
        ("set_setting", {"setting": "metrics.scrape", "value": {"v": GOOD}}, GOOD),
        ("set_setting", {"setting": ["metrics.scrape"], "value": GOOD}, GOOD),
        ("set_setting", {"value": GOOD}, GOOD),
        ("revoke_registration_key", {"registration_id": KEY}, KEY),
        ("get_registration_key", {"registration_id": KEY}, KEY),
        (
            "revoke_registration_key",
            {"registration_id": str(uuid4()), "reason": f"leaked {KEY} in chat"},
            KEY,
        ),
    ],
)
async def test_a_secret_that_is_sent_is_not_kept_logged_or_repeated(
    db: AsyncSession,
    admin: str,
    every_log: list[str],
    tool: str,
    arguments: dict[str, Any],
    secret: str,
) -> None:
    if arguments.get("user_id") == "self":
        user, _ = await user_with_token(db, "viewer", ["*:read"])
        arguments = {**arguments, "user_id": str(user.id)}
    async with mcp_http() as http:
        _, text = await McpCaller(http, admin).call(tool, **arguments)

    assert secret not in text
    assert [r.tool_name for r in await _audit(db)] == [tool]
    await _assert_kept_nowhere(db, every_log, secret)


async def test_a_refused_token_s_password_is_not_kept_or_logged(
    db: AsyncSession, every_log: list[str]
) -> None:
    _, token = await user_with_token(db, "viewer", ["*"])
    async with mcp_http() as http:
        text = await McpCaller(http, token).refused(
            "create_user", username="ada", password=GOOD
        )

    assert text.startswith("FORBIDDEN")
    await _assert_kept_nowhere(db, every_log, GOOD)


@pytest.mark.parametrize(
    "message",
    [
        # Arguments sent as the text of an object, not as one.
        {
            "id": 1,
            "params": {
                "name": "create_user",
                "arguments": f'{{"password": "{GOOD}"}}',
            },
        },
        # No tool named.
        {"id": 1, "params": {"arguments": {"new_password": GOOD}}},
        # No id: read as a notification.
        {
            "params": {
                "name": "reset_user_password",
                "arguments": {"new_password": GOOD},
            },
        },
    ],
    ids=["arguments-as-text", "no-tool", "no-id"],
)
async def test_a_malformed_call_s_password_is_not_logged_or_repeated(
    db: AsyncSession, admin: str, every_log: list[str], message: dict[str, Any]
) -> None:
    async with mcp_http() as http:
        response = await McpCaller(http, admin).send(
            {"jsonrpc": "2.0", "method": "tools/call", **message}
        )

    assert GOOD not in response.text
    await _assert_kept_nowhere(db, every_log, GOOD)


# ── A secret that is made ───────────────────────────────────────────────────


async def test_a_new_registration_key_is_shown_once(
    db: AsyncSession, admin: str, every_log: list[str]
) -> None:
    async with mcp_http() as http:
        caller = McpCaller(http, admin)
        made = await caller.ok("create_registration_key", name="Lab")
        _, one = await caller.call("get_registration_key", registration_id=made["id"])
        _, listed = await caller.call("list_registration_keys", include_revoked=True)
        _, revoked = await caller.call(
            "revoke_registration_key", registration_id=made["id"]
        )

    key = made["key"]
    assert key.startswith("luxswirl_rk_")
    for later in (one, listed, revoked):
        assert made["id"] in later and key not in later
    await _assert_kept_nowhere(db, every_log, key)


async def test_a_new_metrics_token_is_shown_once(
    db: AsyncSession, admin: str, every_log: list[str]
) -> None:
    async with mcp_http() as http:
        caller = McpCaller(http, admin)
        token = (await caller.ok("create_metrics_token"))["token"]
        _, one = await caller.call("get_setting", setting="metrics.bearer_token")
        _, listed = await caller.call("list_settings", category="metrics")

    assert await SettingsCoreService.get_setting(db, "metrics.bearer_token") == token
    for later in (one, listed):
        assert "metrics.bearer_token" in later and token not in later
    await _assert_kept_nowhere(db, every_log, token)


# ── What the audit still says ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("set_setting", {"setting": "security.min_password_length", "value": 14}),
        ("set_setting", {"setting": "metrics.auth_required", "value": True}),
        ("reset_setting", {"setting": "metrics.bearer_token"}),
        (
            "revoke_registration_key",
            {"registration_id": str(uuid4()), "reason": "laptop lost"},
        ),
    ],
)
async def test_the_audit_says_what_was_changed_and_to_what(
    db: AsyncSession, admin: str, tool: str, arguments: dict[str, Any]
) -> None:
    async with mcp_http() as http:
        await McpCaller(http, admin).call(tool, **arguments)

    (row,) = await _audit(db)
    assert row.arguments == arguments


@pytest.mark.parametrize(
    "credential",
    [
        KEY,
        "lsw_" + "aB3-_" * 8,
        "luxswirl_ak_" + "0f" * 16,
        "luxswirl_rs_" + "0f" * 32,
        "luxswirl_metrics_" + "0f" * 24,
    ],
)
def test_the_audit_hides_luxswirl_s_own_credentials_wherever_they_sit(
    credential: str,
) -> None:
    kept = masked_arguments({"search": credential, "note": f"use {credential}, now"})
    assert kept == {"search": "***", "note": "use ***, now"}
    assert masked_arguments({"note": "lsw_docs and luxswirl_agent"}) == {
        "note": "lsw_docs and luxswirl_agent"
    }
