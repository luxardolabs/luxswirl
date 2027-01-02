"""The check form's controls, as its scripts and its labels need them."""

from __future__ import annotations

import re

import pytest
from _paths import BACKEND_ROOT
from fixtures.factories import make_agent, make_check
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_NUMBERS = {
    "check-interval": ("1", "86400"),
    "check-timeout-seconds": ("1", "300"),
    "check-retry-attempts": ("0", "10"),
    "check-retry-interval-seconds": ("1", "300"),
    "check-latency-warn-ms": ("1", "300000"),
    "check-latency-fail-ms": ("1", "300000"),
    "check-resend-notification-after": ("1", "100"),
    "dns-port": ("1", "65535"),
}


async def _edit_form(db: AsyncSession, check_type: str, assertion: dict) -> str:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        check_type=check_type,
        target="http://192.0.2.10/",
        check_config={"assertions": [assertion] * 2},
    )
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as client:
        page = await client.get(f"/checks/{check.id}/edit-form")
    assert page.status_code == 200
    return page.text


async def test_each_number_is_a_whole_one_within_its_limits(db: AsyncSession) -> None:
    """The browser refuses what the server would: a fraction, and one past a limit."""
    async with web_client_as(db, "editor") as client:
        form = (await client.get("/checks/create-form")).text
    shown = {}
    for field in re.findall(r'<input\b[^>]*type="number"[^>]*>', form):
        has = dict(re.findall(r'([\w-]+)="([^"]*)"', field))
        assert has["step"] == "1", field
        shown[has["id"]] = (has["min"], has["max"])
    assert shown == _NUMBERS


@pytest.mark.parametrize(
    ("check_type", "assertion"),
    [
        ("http", {"on": "title", "op": "contains", "value": "Welcome"}),
        ("json", {"query": "status", "op": "exists"}),
    ],
)
async def test_every_field_has_an_id_of_its_own(
    db: AsyncSession, check_type: str, assertion: dict[str, str]
) -> None:
    form = await _edit_form(db, check_type, assertion)
    ids = re.findall(r'\sid="([^"]+)"', form)
    assert sorted(ids) == sorted(set(ids))


async def test_a_row_to_add_has_the_ids_its_script_makes_its_own(
    db: AsyncSession,
) -> None:
    """A row copied with the template's ids would share its labels with the next."""
    script = (BACKEND_ROOT / "static/js/check-assertions.js").read_text()
    assert ".replace('-new-', `-added-${added}-`)" in script
    async with web_client_as(db, "editor") as client:
        form = (await client.get("/checks/create-form")).text
    templates = re.findall(r"<template>(.*?)</template>", form, re.S)
    assert len(templates) == 2
    for row in templates:
        named = re.findall(r'\s(?:id|for)="([^"]+)"', row)
        assert len(named) == 6
        assert all("-new-" in name for name in named)


async def test_a_value_an_operator_does_not_take_is_not_shown(db: AsyncSession) -> None:
    form = await _edit_form(db, "json", {"query": "status", "op": "exists"})
    fields = re.findall(r'<div data-assertion-value class="([^"]*)"', form)
    *stored, to_add = fields
    assert all("sm:invisible" in field for field in stored[-2:])
    assert "sm:invisible" not in to_add


async def test_the_dependents_filters_are_where_the_panel_listens(
    db: AsyncSession,
) -> None:
    """A change in a field bubbles to the element with .dep-filter around it, and Enter
    in a text field is the script's."""
    script = (BACKEND_ROOT / "static/js/dependents-manager.js").read_text()
    assert "`${PANEL} .dep-filter input`" in script
    agent = make_agent()
    db.add(agent)
    await db.flush()
    parent = make_check(agent_id=agent.id)
    db.add(parent)
    await db.flush()
    async with web_client_as(db, "editor") as client:
        panel = (await client.get(f"/checks/{parent.id}/dependents")).text
    assert 'hx-trigger="change from:.dep-filter, keyup' in panel
    around = re.findall(
        r'<div class="[^"]*\bdep-filter\b[^"]*">.*?\sname="(\w+)"', panel, re.S
    )
    assert around == ["search", "check_type", "agent_name", "tags"]


async def test_the_advanced_settings_button_holds_what_its_script_turns(
    db: AsyncSession,
) -> None:
    async with web_client_as(db, "editor") as client:
        form = (await client.get("/checks/create-form")).text
    button = re.search(
        r'<button[^>]*id="advanced-settings-toggle"[^>]*>.*?</button>', form, re.S
    )
    assert button is not None
    assert "data-toggle-advanced-settings" in button[0]
    assert 'aria-controls="advanced-settings-content"' in button[0]
    assert '<span id="advanced-settings-toggle-text">Show</span>' in button[0]
    chevron = button[0].split('id="advanced-settings-toggle-icon"')[1]
    assert "<svg" in chevron
