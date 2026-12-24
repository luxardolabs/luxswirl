"""A form saved exactly as it opened keeps what the check stores, and a create
form posted as a browser posts it stores what it shows."""

from __future__ import annotations

from typing import Any

import pytest
from app.services.core.check_core_service import CheckCoreService
from app.services.core.settings_core_service import SettingsCoreService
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
    "no description": ("ping", IP, {"description": None}, "description"),
    "disabled": ("ping", IP, {"enabled": False}, "enabled"),
    "query": (
        "postgres",
        "postgres://u:p@192.0.2.10/d",
        {"check_config": {"query": "SELECT '\"' < 1 & 2"}},
        "query",
    ),
    "query of two lines": (
        "mysql",
        "mysql://u:p@192.0.2.10/d",
        {"check_config": {"query": "-- backlog\nSELECT id FROM jobs"}},
        "query",
    ),
    "postgres query of two lines": (
        "postgres",
        "postgres://u:p@192.0.2.10/d",
        {"check_config": {"query": "SELECT id\nFROM users"}},
        "query",
    ),
    "json path of two lines": (
        "json",
        URL,
        {"check_config": {"json_path": "a in\nb"}},
        "json_path",
    ),
    "expected value of two lines": (
        "json",
        URL,
        {"check_config": {"expected_value": "a\nb"}},
        "expected_value",
    ),
    "dns answer of two lines": (
        "dns",
        "example.com",
        {"check_config": {"record_type": "TXT", "expect_value": "a\nb"}},
        "expect_value",
    ),
    "tags": ("ping", IP, {"tags": ["eu", "prod"]}, "tags"),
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


async def test_an_emptied_description_is_cleared(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, check_type="ping", target=IP, description="None"
    )
    db.add(check)
    await db.flush()
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(db, web, check, "update", None, description="")
    assert not saved.description


# What a check with none of a setting runs as, and that setting's column or field.
UNSET: dict[str, tuple[str, str, object, dict[str, Any]]] = {
    "timeout_seconds": ("ping", IP, 5, {"timeout_seconds": None}),
    "interval_seconds": ("ping", IP, 60, {"interval_seconds": None}),
    "retry_attempts": ("ping", IP, 0, {"retry_attempts": None}),
    "expected_status": ("http", URL, 200, {}),
    "http_method": ("http", URL, "GET", {}),
    "verify_ssl": ("http", URL, True, {}),
    "nameserver": ("dns", "example.com", "1.1.1.1", {}),
    "port": ("dns", "example.com", 53, {}),
}


async def _unset(db: AsyncSession, name: str) -> Any:
    """A check that holds no `name`, under settings that say another value than the
    agent uses."""
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.set_setting(db, "check.default_expected_status", 204)
    await SettingsCoreService.set_setting(db, "check.default_timeout", 11)
    await SettingsCoreService.set_setting(db, "check.default_interval", 90)
    check_type, target, _, fields = UNSET[name]
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        display_name="c",
        check_type=check_type,
        target=target,
        check_config={"record_type": "A"} if check_type == "dns" else {},
    )
    db.add(check)
    await db.flush()
    # After the insert, which gives a column left out its default.
    for column, value in fields.items():
        setattr(check, column, value)
    await db.flush()
    assert getattr(check, name) is None
    return check


@pytest.mark.parametrize("name", UNSET)
async def test_a_setting_a_check_has_none_of_is_not_stored_by_an_untouched_save(
    db: AsyncSession, name: str
) -> None:
    check = await _unset(db, name)
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(db, web, check, "update")
    assert getattr(saved, name) is None


@pytest.mark.parametrize("name", UNSET)
async def test_a_clone_of_a_check_with_no_setting_runs_as_its_source(
    db: AsyncSession, name: str
) -> None:
    check = await _unset(db, name)
    async with await forms._signed_in(db, "admin") as web:
        clone = await forms._saved(db, web, check, "clone")
    assert getattr(clone, name) in (None, UNSET[name][2])


async def test_an_edited_setting_a_check_had_none_of_is_stored(
    db: AsyncSession,
) -> None:
    check = await _unset(db, "expected_status")
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(
            db,
            web,
            check,
            "update",
            None,
            expected_status="204",
            timeout_seconds="7",
        )
    assert (saved.expected_status, saved.timeout_seconds) == (204, 7)


async def test_one_status_put_in_place_of_several_is_stored(db: AsyncSession) -> None:
    """200 is what a check with no rule runs as; this one had a rule."""
    check = await _unset(db, "expected_status")
    check.check_config = {"accepted_statuses": ["200", "401"]}
    await db.flush()
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(
            db, web, check, "update", None, expected_status="200"
        )
    assert (saved.expected_status, saved.accepted_statuses) == (200, None)


@pytest.mark.parametrize("length", [200, 250, 255])
async def test_an_untouched_clone_of_a_long_name_is_taken(
    db: AsyncSession, length: int
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="n" * length)
    db.add(check)
    await db.flush()
    async with await forms._signed_in(db, "admin") as web:
        clone = await forms._saved(db, web, check, "clone")
    assert clone.display_name.endswith("-clone")
    assert len(clone.display_name) <= 255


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
