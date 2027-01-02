"""Every field a person fills in the check form, in the dashboard's bulk edit, in the
maintenance window form and in the forms of a heartbeat and of a group has a label that
names it to a screen reader and takes the click."""

from __future__ import annotations

import re

import pytest
from fixtures.factories import make_agent, make_check
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_FIELD = re.compile(r"<(?:input|select|textarea)\b[^>]*>", re.S)
_ATTR = re.compile(r'\s([\w-]+)="([^"]*)"')
_WRAPPED = re.compile(r"<label\b[^>]*>(?:(?!</label>).)*</label>", re.S)


@pytest.mark.parametrize(
    "path",
    [
        "/checks/create-form",
        "/dashboard",
        "/heartbeat-groups/new",
        "/heartbeats/new",
        "/maintenance-windows",
        "/maintenance-windows/new",
    ],
)
async def test_each_field_has_its_own_label(db: AsyncSession, path: str) -> None:
    async with web_client_as(db, "editor") as client:
        page = await client.get(path)
    assert page.status_code == 200
    _assert_labelled(page.text)


@pytest.mark.parametrize(
    ("check_type", "assertion"),
    [
        ("http", {"on": "title", "op": "contains", "value": "Welcome"}),
        ("json", {"query": "status", "op": "exists"}),
    ],
)
async def test_each_field_of_an_assertion_has_its_own_label(
    db: AsyncSession, check_type: str, assertion: dict[str, str]
) -> None:
    """The rows a check has, and the one the form's script adds."""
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
    # Two rows, and the template of each kind of list.
    assert page.text.count('name="assertion_op"') == 4
    _assert_labelled(page.text)


async def test_a_tcp_checks_own_fields_have_a_label(db: AsyncSession) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, check_type="tcp", target="broker.example.com:8883"
    )
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as client:
        page = await client.get(f"/checks/{check.id}/edit-form")
    assert page.status_code == 200
    assert 'name="tls"' in page.text
    _assert_labelled(page.text)


def _assert_labelled(page: str) -> None:
    named = re.findall(r'<label\b[^>]*\sfor="([^"]+)"', page)
    ids = re.findall(r'\sid="([^"]+)"', page)
    inside = set(_FIELD.findall(" ".join(w[0] for w in _WRAPPED.finditer(page))))

    unnamed = []
    for field in _FIELD.findall(page):
        attrs = dict(_ATTR.findall(field))
        if attrs.get("type") == "hidden" or field in inside:
            continue
        if not {"aria-label", "aria-labelledby"} & attrs.keys() and (
            attrs.get("id") not in named
        ):
            unnamed.append(attrs.get("name") or attrs.get("id") or field)
    assert not unnamed
    assert [i for i in named if ids.count(i) != 1] == []
