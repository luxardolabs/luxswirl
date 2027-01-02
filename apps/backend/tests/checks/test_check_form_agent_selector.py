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
from app.core.exceptions import ValidationException
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate
from app.services.core.check_core_service import CheckCoreService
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
NAMES_NONE = {"null": None, "an empty object": {}, "an empty list": []}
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
        assert re.search(r">\s*edge-1\s*<", page)
        assert re.search(r">\s*edge &lt;2&gt;\s*<", page)


@pytest.mark.parametrize("name", NAMES_NONE)
async def test_a_check_stored_with_no_selector_is_given_none(
    db: AsyncSession, name: str
) -> None:
    """Its form says so and posts nothing until the agents are chosen: an empty tag
    selector under ALL would place it on every tagged agent."""
    check = await _stored(db, NAMES_NONE[name])
    page = await _page(db, check, "update")
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(db, web, check, "update")

    assert _given(page)["stored"] is None
    assert _given(page)["showsTags"] is False
    assert "names no agents, so nothing runs it" in page
    assert "data-replace-selector" in page
    assert re.search(r'id="selector-by-tag"\s+class="hidden"', page)
    assert saved.agent_selector == NAMES_NONE[name]


@pytest.mark.parametrize("name", NAMES_NONE)
async def test_a_clone_of_a_check_with_no_selector_asks_for_one(
    db: AsyncSession, name: str
) -> None:
    check = await _stored(db, NAMES_NONE[name])
    page = await _page(db, check, "clone")
    async with await forms._signed_in(db, "admin") as web:
        refused = await web.post(
            f"/checks/{check.id}/clone",
            data=dict(forms._posted(page)),
            headers={"HX-Request": "true"},
        )

    assert "A clone needs some" in page
    assert _given(page)["showsTags"] is False
    assert refused.status_code == 422
    assert "check needs an agent_selector" in refused.headers["HX-Trigger"]


@pytest.mark.parametrize("stored", ["ANY", "All", "some"])
async def test_a_clone_reads_the_match_mode_as_the_matcher_does(
    db: AsyncSession, stored: str
) -> None:
    """A stored mode other than exactly `any` asks for every tag."""
    selector = {"tags": ["prod", "eu"], "match_mode": stored}
    check = await _stored(db, selector)
    async with await forms._signed_in(db, "admin") as web:
        clone = await forms._saved(db, web, check, "clone")

    assert clone.agent_selector == {**selector, "match_mode": "all"}


async def test_an_export_reads_the_match_mode_as_the_matcher_does(
    db: AsyncSession,
) -> None:
    check = await _stored(db, {"tags": ["prod"], "match_mode": "ANY"})
    async with await forms._signed_in(db, "admin") as web:
        exported = await web.get(f"/agents/{check.agent_id}/export")

    assert exported.status_code == 200, exported.text[:300]
    (entry,) = exported.json()["checks"]
    assert entry["agent_selector"] == {"tags": ["prod"], "match_mode": "all"}


async def test_a_clone_of_an_unreadable_selector_asks_for_another(
    db: AsyncSession,
) -> None:
    """No new check is made with one."""
    check = await _stored(db, NOT_BY_TAG["unreadable"])
    page = await _page(db, check, "clone")
    async with await forms._signed_in(db, "admin") as web:
        status = await forms._save(web, check, "clone", forms._posted(page))

    assert "A clone needs another" in page
    assert status == 422


@pytest.mark.parametrize(
    "selector",
    [
        {"match_mode": "any"},
        {"agent_ids": []},
        {"tags": [], "match_mode": "any"},
        ["eu", "us"],
        ["prod"],
        "prod",
        5,
    ],
    ids=json.dumps,
)
async def test_a_clone_of_a_selector_that_names_no_agents_is_refused(
    db: AsyncSession, selector: Any
) -> None:
    check = await _stored(db, selector)
    page = await _page(db, check, "clone")
    async with await forms._signed_in(db, "admin") as web:
        status = await forms._save(web, check, "clone", forms._posted(page))

    assert status == 422
    assert len(await CheckCoreService.list_checks_for_agent(db, check.agent_id)) == 1


@pytest.mark.parametrize(
    "selector",
    [{"region": "eu"}, {"agent_ids": []}, {"tags": [], "match_mode": "any"}],
    ids=json.dumps,
)
async def test_a_new_check_that_names_no_agents_is_refused(
    db: AsyncSession, selector: dict[str, Any]
) -> None:
    agent = make_agent(tags=["prod"])
    db.add(agent)
    await db.flush()
    new = {"check_type": "ping", "target": "192.0.2.10", "assignment_mode": "replicate"}
    with pytest.raises(ValidationException, match="needs an agent_selector"):
        await CheckCoreService.create_check(
            db, agent.id, CheckCreate(display_name="c", agent_selector=selector, **new)
        )
    every = {"tags": [], "match_mode": "all"}
    made = await CheckCoreService.create_check(
        db, agent.id, CheckCreate(display_name="c", agent_selector=every, **new)
    )
    assert made.agent_selector == every


async def test_another_setting_of_a_check_that_names_no_agents_is_edited(
    db: AsyncSession,
) -> None:
    check = await _stored(db, {"match_mode": "any"})
    check.check_type = "http"
    check.target = "http://192.0.2.10/"
    await db.flush()
    async with await forms._signed_in(db, "admin") as web:
        saved = await forms._saved(
            db, web, check, "update", None, expected_status="200, 401"
        )

    assert saved.accepted_statuses == ["200", "401"]
    assert saved.agent_selector == {"match_mode": "any"}


@pytest.mark.parametrize("selector", [{"tags": 5}, {"tags": ["prod"]}, 5], ids=str)
async def test_a_clone_of_a_manual_check_leaves_the_selector_it_kept(
    db: AsyncSession, selector: Any
) -> None:
    """It places the check nowhere, and the form shows none."""
    check = await _stored(db, selector, "manual")
    async with await forms._signed_in(db, "admin") as web:
        clone = await forms._saved(db, web, check, "clone")

    assert clone.agent_selector is None


@pytest.mark.parametrize("selector", [BY_TAG["tags"], NOT_BY_TAG["names"]], ids=str)
@FORMS
async def test_a_manual_check_put_back_to_a_mode_keeps_its_selector(
    db: AsyncSession, action: str, selector: dict[str, Any]
) -> None:
    check = await _stored(db, selector, "manual")
    page = await _page(db, check, action)
    (url,) = re.findall(r'hx-get="(/checks/assignment-mode-selector[^"]*)"', page)
    async with await forms._signed_in(db, "admin") as web:
        # htmx adds the mode to the link the picker names.
        arrived = await web.get(f"{unescape(url)}&assignment_mode=replicate")
        assert arrived.status_code == 200, arrived.text[:300]
        fields = [
            ("assignment_mode", "replicate") if name == "assignment_mode" else (name, v)
            for name, v in forms._posted(page)
        ]
        assert 'id="agent-selector-hidden" value="" disabled' in arrived.text
        assert await forms._save(web, check, action, fields) == 200
    by_tag = "agent_ids" not in selector
    assert _given(arrived.text)["stored"] == (selector if by_tag else None)
    assert _given(arrived.text)["showsTags"] is by_tag
    await db.refresh(check)
    checks = await CheckCoreService.list_checks_for_agent(db, check.agent_id)
    (saved,) = [c for c in checks if (c.id == check.id) == (action == "update")]
    assert (saved.assignment_mode, saved.agent_selector) == ("replicate", selector)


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
