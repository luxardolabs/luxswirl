"""A form saved exactly as it opened keeps what the check stores, and a create
form posted as a browser posts it stores what it shows."""

from __future__ import annotations

from typing import Any

import pytest
from app.services.core.check_core_service import CheckCoreService
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

URL = "http://192.0.2.10/"
IP = "192.0.2.10"
CASES: dict[str, tuple[str, str, dict[str, Any], str]] = {
    "retry 3 (control)": ("ping", IP, {"retry_attempts": 3}, "retry_attempts"),
    "retry 0": ("ping", IP, {"retry_attempts": 0}, "retry_attempts"),
    "interval 90 (control)": ("ping", IP, {"interval_seconds": 90}, "interval_seconds"),
    "method PUT (control)": (
        "http",
        URL,
        {"check_config": {"http_method": "PUT"}},
        "http_method",
    ),
    "method PATCH": (
        "http",
        URL,
        {"check_config": {"http_method": "PATCH"}},
        "http_method",
    ),
    "method DELETE": (
        "http",
        URL,
        {"check_config": {"http_method": "DELETE"}},
        "http_method",
    ),
    "description": ("ping", IP, {"description": "a\n<b>&amp;"}, "description"),
    "disabled": ("ping", IP, {"enabled": False}, "enabled"),
    "query": (
        "postgres",
        "postgres://u:p@192.0.2.10/d",
        {"check_config": {"query": "SELECT '\"' < 1 & 2"}},
        "query",
    ),
}


@pytest.mark.parametrize("action", ["update", "clone"])
@pytest.mark.parametrize("case", CASES)
async def test_saving_a_form_untouched_keeps_the_setting(
    db: AsyncSession, case: str, action: str
) -> None:
    check_type, target, fields, name = CASES[case]
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        display_name="c",
        check_type=check_type,
        target=target,
        **fields,
    )
    db.add(check)
    await db.flush()
    before = getattr(check, name)
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(db, web, check, action)
    assert getattr(saved, name) == before


NEW: dict[str, tuple[str, dict[str, Any]]] = {
    "ping": (IP, {}),
    "tcp": (f"{IP}:22", {}),
    "http": (URL, {"http_method": "GET", "expected_status": 200, "verify_ssl": True}),
    "json": (URL, {"http_method": "GET", "expected_status": 200, "verify_ssl": True}),
    "dns": (
        "example.com",
        {"record_type": "A", "nameserver": "1.1.1.1", "port": 53},
    ),
    "mysql": (f"mysql://u:p@{IP}/d", {}),
    "postgres": (f"postgres://u:p@{IP}/d", {}),
}


@pytest.mark.parametrize("check_type", NEW)
@pytest.mark.parametrize("ssl", [True, False], ids=["ticked", "unticked"])
async def test_a_create_form_with_only_its_required_fields_filled(
    db: AsyncSession, check_type: str, ssl: bool
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    target, config = NEW[check_type]
    typed: dict[str, str | None] = {
        "agent_id": str(agent.id),
        "display_name": "new",
        "target": target,
    }
    if not ssl:
        typed |= {"enabled": None}
        if "verify_ssl" in config:
            typed |= {"verify_ssl": None}
            config = config | {"verify_ssl": False}
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get("/checks/create-form")
        data: dict[str, list[str]] = {}
        for name, value in forms._posted(page.text, check_type, **typed):
            data.setdefault(name, []).append(value)
        made = await web.post(
            "/checks/create", data=data, headers={"HX-Request": "true"}
        )
    assert made.status_code == 200, made.text[:300]
    (check,) = await CheckCoreService.list_checks_for_agent(db, agent.id)
    stored = {k: v for k, v in (check.check_config or {}).items() if v is not None}
    assert (check.check_type, check.target, check.enabled) == (check_type, target, ssl)
    assert stored == config
    assert (check.tags or None, check.depends_on_check_id) == (None, None)
