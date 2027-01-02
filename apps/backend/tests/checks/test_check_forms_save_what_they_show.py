"""The check edit and clone forms save every field they show.

Each form is fetched and posted as a browser posts it: every named field, but
none inside a disabled fieldset and no unticked box, the section shown for the
chosen type enabled (`showSection` in check-form.js). What the person changed on
the screen is what the check holds: its type, a dns or database setting, a field
they emptied, an unticked box.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from html.parser import HTMLParser
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.main import app
from app.models.check_model import Check
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_core_service import CheckCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from fixtures.factories import make_agent, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# The sections check-form.js shows for each type.
SECTIONS = {
    "http": {"http-fields", "page-assertions"},
    "json": {"http-fields", "json-fields"},
    "dns": {"dns-fields"},
    "mysql": {"mysql-fields"},
    "postgres": {"postgres-fields"},
    "synthetic": {"synthetic-fields"},
}
ALL_SECTIONS = set().union(*SECTIONS.values()) | {"bulk-fields"}
STORED: dict[str, tuple[str, dict[str, Any]]] = {
    "ping": ("192.0.2.10", {}),
    "tcp": ("192.0.2.10:22", {}),
    "http": (
        "http://192.0.2.10/",
        {
            "http_method": "POST",
            "verify_ssl": True,
            "expected_status": 204,
            "assertions": [
                {"on": "title", "op": "contains", "value": 'Fish & "Chips"'},
                {"on": "body", "op": "not_contains", "value": " two  spaces "},
                {"on": "body", "op": "matches", "value": "^a\\d+$"},
            ],
        },
    ),
    "json": (
        "http://192.0.2.10/",
        {
            "http_method": "GET",
            "verify_ssl": True,
            "expected_status": 200,
            "json_path": "a.b",
            "expected_value": "1",
        },
    ),
    "dns": (
        "example.com",
        {
            "record_type": "MX",
            "nameserver": "192.0.2.53",
            "port": 5353,
            "expect_value": "mail",
        },
    ),
    "mysql": (
        "mysql://u:p@192.0.2.10/d",
        {"connection_string": "mysql://u:p@192.0.2.9/d", "query": "SELECT 1"},
    ),
    "postgres": (
        "postgres://u:p@192.0.2.10/d",
        {"connection_string": "postgres://u:p@192.0.2.9/d", "query": "SELECT 1"},
    ),
}


class _Form(HTMLParser):
    """The fields a browser posts from a page's form, in order."""

    def __init__(self, check_type: str | None) -> None:
        super().__init__()
        self.shown = None if check_type is None else SECTIONS.get(check_type, set())
        self.fields: list[list[str]] = []
        # Whether each field's section is on the screen, to type into.
        self.seen: list[bool] = []
        # Each open block: whether it is a section off the screen, and disabled.
        self.blocks: list[tuple[bool, bool]] = []
        self.select: list[str] | None = None
        self.text: list[str] | None = None
        self.in_form = False
        self.in_template = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        # A row to add: a browser draws and posts nothing of it.
        self.in_template = self.in_template or tag == "template"
        if self.in_template:
            return
        self.in_form = self.in_form or tag == "form"
        if tag in ("div", "fieldset"):
            off = False
            if a.get("id") in ALL_SECTIONS:
                hidden = "hidden" in a.get("class", "").split()
                off = hidden if self.shown is None else a["id"] not in self.shown
            self.blocks.append((off, off and tag == "fieldset"))
        if not self.in_form or any(disabled for _, disabled in self.blocks):
            return
        before = len(self.fields)
        self._field(tag, a)
        if len(self.fields) > before:
            self.seen.append(not any(off for off, _ in self.blocks))

    def _field(self, tag: str, a: dict[str, str]) -> None:
        if tag == "option" and self.select is not None:
            # The first stands until another is selected, a blank one too.
            if len(self.select) == 2 or "selected" in a:
                self.select[1:] = [a.get("value", ""), "picked"]
        elif not a.get("name") or "disabled" in a:
            return
        elif tag == "select":
            self.select = [a["name"], ""]
            self.fields.append(self.select)
        elif tag == "textarea":
            self.text = [a["name"], ""]
            self.fields.append(self.text)
        elif tag == "input":
            box = a.get("type") in ("checkbox", "radio")
            value = a.get("value", "on" if box else "")
            if a.get("type", "text") == "text":
                # A browser strips the line breaks of a one-line field's value.
                value = value.replace("\r", "").replace("\n", "")
            if not box or "checked" in a:
                self.fields.append([a["name"], value])

    def handle_data(self, data: str) -> None:
        if self.text is not None:
            self.text[1] += data

    def handle_endtag(self, tag: str) -> None:
        if self.in_template:
            self.in_template = tag != "template"
        elif tag in ("div", "fieldset"):
            self.blocks.pop()
        elif tag == "select":
            self.select = None
        elif tag == "textarea" and self.text is not None:
            # A browser drops a line break right after the tag.
            self.text[1] = self.text[1].removeprefix("\n")
            self.text = None
        elif tag == "form":
            self.in_form = False


def _posted(
    page: str, check_type: str | None = None, **changes: str | None
) -> list[tuple[str, str]]:
    """The form as posted once `changes` are typed in; None unticks a box."""
    form = _Form(check_type)
    form.feed(page)
    fields = [(f[0], f[1]) for f in form.fields]
    if check_type is not None:
        changes["check_type"] = check_type
    for name, value in changes.items():
        if name == "tags" and value is not None:
            # check-form.js adds the field once a tag is changed.
            fields.append((name, value))
            form.seen.append(True)
            continue
        where = [i for i, (n, _) in enumerate(fields) if n == name and form.seen[i]]
        assert where, f"the form shows no {name}"
        if value is None:
            del fields[where[-1]], form.seen[where[-1]]
        else:
            fields[where[-1]] = (name, value)
    return fields


@pytest_asyncio.fixture
async def agent_id(db: AsyncSession) -> UUID:
    agent = make_agent(features=list(AGENT_FEATURES))
    db.add(agent)
    await db.flush()
    return agent.id


async def _signed_in(db: AsyncSession, role: str) -> AsyncClient:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    client.cookies.set(settings.security.session_cookie_name, token)
    return client


@pytest_asyncio.fixture
async def web(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    async with await _signed_in(db, "admin") as c:
        yield c


async def _stored(db: AsyncSession, agent_id: UUID, check_type: str) -> Check:
    target, config = STORED[check_type]
    check = make_check(
        agent_id=agent_id,
        display_name="c",
        check_type=check_type,
        target=target,
        check_config=dict(config),
    )
    db.add(check)
    await db.flush()
    return check


async def _save(
    web: AsyncClient, check: Check, action: str, fields: list[tuple[str, str]]
) -> int:
    data: dict[str, list[str]] = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)
    response = await web.post(
        f"/checks/{check.id}/{action}", data=data, headers={"HX-Request": "true"}
    )
    return response.status_code


async def _saved(
    db: AsyncSession,
    web: AsyncClient,
    check: Check,
    action: str,
    check_type: str | None = None,
    **changes: str | None,
) -> Check:
    """The check an edit or a clone leaves, posted from its own form."""
    form = "edit-form" if action == "update" else "clone-form"
    page = await web.get(f"/checks/{check.id}/{form}")
    assert page.status_code == 200, page.text[:300]
    fields = _posted(page.text, check_type, **changes)
    assert await _save(web, check, action, fields) == 200
    if action == "update":
        await db.refresh(check)
        return check
    (clone,) = [
        c
        for c in await CheckCoreService.list_checks_for_agent(db, check.agent_id)
        if c.id != check.id
    ]
    return clone


ACTIONS = pytest.mark.parametrize("action", ["update", "clone"])


@ACTIONS
@pytest.mark.parametrize("check_type", STORED)
async def test_a_form_saved_as_it_opened_changes_no_setting(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, action: str, check_type: str
) -> None:
    check = await _stored(db, agent_id, check_type)
    saved = await _saved(db, web, check, action)
    target, config = STORED[check_type]
    assert (saved.check_type, saved.target) == (check_type, target)
    assert (saved.check_config or {}) == config


@ACTIONS
@pytest.mark.parametrize(
    ("check_type", "field", "value"),
    [
        ("dns", "record_type", "TXT"),
        ("dns", "nameserver", "192.0.2.54"),
        ("dns", "port", "5354"),
        ("dns", "expect_value", "other"),
        ("mysql", "connection_string", "mysql://u:p@192.0.2.8/d"),
        ("mysql", "query", "SELECT 2"),
        ("postgres", "connection_string", "postgres://u:p@192.0.2.8/d"),
        ("postgres", "query", "SELECT 2"),
        ("json", "json_path", "c.d"),
        ("http", "expected_status", "301"),
    ],
)
async def test_an_edited_setting_is_saved(
    db: AsyncSession,
    web: AsyncClient,
    agent_id: UUID,
    action: str,
    check_type: str,
    field: str,
    value: str,
) -> None:
    check = await _stored(db, agent_id, check_type)
    saved = await _saved(db, web, check, action, None, **{field: value})
    assert str(getattr(saved, field)) == value
    others = {k: v for k, v in STORED[check_type][1].items() if k != field}
    assert {k: (saved.check_config or {})[k] for k in others} == others


@ACTIONS
@pytest.mark.parametrize(
    ("check_type", "field"),
    [
        ("dns", "nameserver"),
        ("dns", "port"),
        ("dns", "expect_value"),
        ("mysql", "connection_string"),
        ("postgres", "query"),
        ("http", "expected_status"),
    ],
)
async def test_an_emptied_setting_is_cleared(
    db: AsyncSession,
    web: AsyncClient,
    agent_id: UUID,
    action: str,
    check_type: str,
    field: str,
) -> None:
    check = await _stored(db, agent_id, check_type)
    saved = await _saved(db, web, check, action, None, **{field: ""})
    assert getattr(saved, field) is None
    others = {k: v for k, v in STORED[check_type][1].items() if k != field}
    assert saved.check_config == others


@ACTIONS
async def test_emptied_tags_parent_and_resend_are_cleared(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, action: str
) -> None:
    parent = make_check(agent_id=agent_id, display_name="parent")
    db.add(parent)
    await db.flush()
    other = make_agent()
    db.add(other)
    await db.flush()
    check = await _stored(db, other.id, "ping")
    check.tags = ["a"]
    check.resend_notification_after = 3
    check.depends_on_check_id = parent.id
    await db.flush()
    saved = await _saved(
        db,
        web,
        check,
        action,
        None,
        tags="",
        resend_notification_after="",
        depends_on_check_id="",
    )
    assert (saved.tags, saved.resend_notification_after) == (None, None)
    assert saved.depends_on_check_id is None


@ACTIONS
async def test_an_emptied_timeout_and_retry_pair_are_cleared(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, action: str
) -> None:
    """A clone, like the retry interval, always holds a value: the one a check with
    none runs at."""
    check = await _stored(db, agent_id, "ping")
    check.timeout_seconds = 42
    check.retry_attempts = 7
    check.retry_interval_seconds = 99
    await db.flush()
    saved = await _saved(
        db,
        web,
        check,
        action,
        None,
        timeout_seconds="",
        retry_attempts="",
        retry_interval_seconds="",
    )
    held = (saved.timeout_seconds, saved.retry_attempts, saved.retry_interval_seconds)
    assert held == ((None, None, 30) if action == "update" else (5, 0, 30))


@ACTIONS
async def test_an_unticked_ssl_box_is_saved(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, action: str
) -> None:
    check = await _stored(db, agent_id, "http")
    saved = await _saved(db, web, check, action, None, verify_ssl=None)
    assert saved.verify_ssl is False


@ACTIONS
async def test_a_check_that_never_set_ssl_verification_keeps_it_on(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, action: str
) -> None:
    check = await _stored(db, agent_id, "http")
    check.check_config = {"http_method": "GET"}
    await db.flush()
    saved = await _saved(db, web, check, action)
    assert saved.verify_ssl is (None if action == "update" else True)


@ACTIONS
async def test_a_check_with_no_retries_set_still_runs_none(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, action: str
) -> None:
    """A stored null runs none, so the form shows 0, not the default for a new one."""
    check = await _stored(db, agent_id, "http")
    check.retry_attempts = None
    await db.flush()
    page = await web.get(f"/checks/{check.id}/edit-form")
    assert dict(_posted(page.text))["retry_attempts"] == "0"
    saved = await _saved(db, web, check, action)
    assert saved.retry_attempts == (None if action == "update" else 0)


@ACTIONS
async def test_a_changed_type_is_saved_with_its_settings(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, action: str
) -> None:
    check = await _stored(db, agent_id, "postgres")
    saved = await _saved(
        db,
        web,
        check,
        action,
        "dns",
        target="example.org",
        record_type="AAAA",
        nameserver="192.0.2.55",
        port="5355",
    )
    assert (saved.check_type, saved.target) == ("dns", "example.org")
    assert saved.check_config == {
        "record_type": "AAAA",
        "nameserver": "192.0.2.55",
        "port": 5355,
    }


@pytest.mark.parametrize("kind", ["to synthetic", "of a synthetic"])
async def test_only_an_admin_changes_a_type_to_or_from_synthetic(
    db: AsyncSession, web: AsyncClient, agent_id: UUID, kind: str
) -> None:
    script = "async def run_check(page):\n    return {'status': 'success'}\n"
    if kind == "to synthetic":
        check = await _stored(db, agent_id, "http")
        new, changes = "synthetic", {"script_code": script}
    else:
        check = make_check(
            agent_id=agent_id,
            check_type="synthetic",
            target="https://192.0.2.10/",
            script_code=script,
        )
        db.add(check)
        await db.flush()
        new, changes = "http", {}
    was = check.check_type
    page = await web.get(f"/checks/{check.id}/edit-form")
    fields = _posted(page.text, new, **changes)

    async with await _signed_in(db, "editor") as editor:
        assert await _save(editor, check, "update", fields) == 403
    await db.refresh(check)
    assert check.check_type == was

    assert await _save(web, check, "update", fields) == 200
    await db.refresh(check)
    assert check.check_type == new


async def test_only_the_create_form_offers_the_bulk_import(
    db: AsyncSession, web: AsyncClient, agent_id: UUID
) -> None:
    check = await _stored(db, agent_id, "ping")
    offer = 'value="http-bulk"'
    assert offer in (await web.get("/checks/create-form")).text
    for form in ("edit-form", "clone-form"):
        assert offer not in (await web.get(f"/checks/{check.id}/{form}")).text


async def test_a_new_mysql_checks_connection_string_is_saved(
    db: AsyncSession, web: AsyncClient, agent_id: UUID
) -> None:
    page = await web.get("/checks/create-form")
    fields = _posted(
        page.text,
        "mysql",
        agent_id=str(agent_id),
        display_name="db",
        target="mysql://u:p@192.0.2.10/d",
        connection_string="mysql://u:p@192.0.2.9/d",
        query="SELECT 1",
    )
    data: dict[str, list[str]] = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)
    made = await web.post("/checks/create", data=data, headers={"HX-Request": "true"})
    assert made.status_code == 200, made.text[:300]
    (check,) = await CheckCoreService.list_checks_for_agent(db, agent_id)
    assert check.check_config == STORED["mysql"][1]
