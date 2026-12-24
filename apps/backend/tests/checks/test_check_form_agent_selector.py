"""The check form keeps the agent selector a check has, unless it is changed there.

The stored tags reach the page for `check-assignment-selector.js` to draw, and the
field it posts from arrives disabled, so a form saved untouched posts no selector. One
that tags cannot show (agents by name, or a shape no rule reads) is said to be there.
What the script does with a click needs a browser; this holds what it is given, and
that what it posts is stored.
"""

from __future__ import annotations

import json
import re
from html import unescape
from typing import Any

import pytest
from _paths import BACKEND_ROOT
from app.models.check_model import Check
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_agent, make_check
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BY_TAG = {
    "tags": {"tags": ["prod", "it's <b>"], "match_mode": "any"},
    "tags alone": {"tags": ["prod"]},
    "another key": {"tags": ["prod"], "note": "kept", "match_mode": "ALL"},
    "no tags": {"tags": [], "match_mode": "all"},
}
NOT_BY_TAG = {
    "names": {"agent_ids": ["edge-1", "edge <2>"], "tags": ["prod"]},
    "unreadable": {"tags": 5},
    "neither": {"match_mode": "any"},
}
FORMS = pytest.mark.parametrize("action", ["update", "clone"])


async def _stored(db: AsyncSession, selector: Any, mode: str = "replicate") -> Check:
    agent = make_agent(tags=["prod"])
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id,
        display_name="c",
        check_type="ping",
        target="192.0.2.10",
        assignment_mode=mode,
        agent_selector=selector,
    )
    db.add(check)
    await db.flush()
    return check


async def _page(db: AsyncSession, check: Check, action: str) -> str:
    path = "edit-form" if action == "update" else "clone-form"
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{check.id}/{path}")
    assert page.status_code == 200, page.text[:300]
    return page.text


def _given(page: str) -> dict[str, Any]:
    """What the script is given to draw."""
    (raw,) = re.findall(r"data-selector-editor='([^']*)'", page)
    given: dict[str, Any] = json.loads(unescape(raw))
    return given


@pytest.mark.parametrize("mode", ["replicate", "distribute"])
@pytest.mark.parametrize(
    ("name", "action"),
    [
        *((name, "update") for name in (*BY_TAG, *NOT_BY_TAG)),
        *((name, "clone") for name in ("tags", "tags alone", "no tags", "names")),
    ],
)
async def test_a_form_saved_untouched_keeps_the_selector(
    db: AsyncSession, name: str, mode: str, action: str
) -> None:
    selector = (BY_TAG | NOT_BY_TAG)[name]
    check = await _stored(db, selector, mode)
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(db, web, check, action)

    assert saved.agent_selector == selector
    assert saved.assignment_mode == mode


@FORMS
@pytest.mark.parametrize("name", BY_TAG)
async def test_the_stored_tags_are_given_to_be_drawn(
    db: AsyncSession, name: str, action: str
) -> None:
    page = await _page(db, await _stored(db, BY_TAG[name]), action)

    assert _given(page)["stored"] == BY_TAG[name]
    assert _given(page)["showsTags"] is True
    assert "data-replace-selector" not in page


@FORMS
@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("names", "chosen by name"),
        ("unreadable", "cannot be read"),
        ("neither", "cannot be read"),
    ],
)
async def test_a_selector_tags_cannot_show_is_said_to_be_there(
    db: AsyncSession, name: str, said: str, action: str
) -> None:
    page = await _page(db, await _stored(db, NOT_BY_TAG[name]), action)

    assert _given(page) == {"stored": None, "availableTags": ["prod"]} | {
        "showsTags": False
    }
    assert said in page
    assert "data-replace-selector" in page
    assert re.search(r'id="selector-by-tag"\s+class="hidden"', page)
    if name == "names":
        assert ">edge-1<" in page
        assert ">edge &lt;2&gt;<" in page


async def test_a_clone_of_an_unreadable_selector_asks_for_another(
    db: AsyncSession,
) -> None:
    """No new check is made with one."""
    check = await _stored(db, NOT_BY_TAG["unreadable"])
    page = await _page(db, check, "clone")
    async with await forms._signed_in(db, "admin") as web:
        status = await forms._save(web, check, "clone", forms._posted(page))

    assert "A clone needs another" in page
    assert status == 400


async def test_a_mode_chosen_in_a_form_brings_an_empty_selector(
    db: AsyncSession,
) -> None:
    db.add(make_agent(tags=["prod"]))
    await db.flush()
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(
            "/checks/assignment-mode-selector", params={"assignment_mode": "replicate"}
        )

    assert _given(page.text) == {
        "stored": None,
        "availableTags": ["prod"],
        "showsTags": True,
    }


async def test_the_selector_the_script_posts_is_stored(db: AsyncSession) -> None:
    check = await _stored(db, BY_TAG["tags"])
    changed = {"tags": ["prod", "eu"], "match_mode": "any"}
    page = await _page(db, check, "update")
    fields = [*forms._posted(page), ("agent_selector", json.dumps(changed))]
    async with await forms._signed_in(db, "admin") as web:
        answered = await web.post(
            f"/checks/{check.id}/update",
            data=dict(fields),
            headers={"HX-Request": "true"},
        )
    assert answered.status_code == 200, answered.text[:300]
    await db.refresh(check)

    assert check.agent_selector == changed


def test_the_script_sets_the_selector_up_as_the_form_opens() -> None:
    script = (BACKEND_ROOT / "static/js/check-assignment-selector.js").read_text()

    assert "onPanelForm('form[data-existing-tags]'" in script
