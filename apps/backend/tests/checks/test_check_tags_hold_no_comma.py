"""A new check tag holds no comma, by any way in, as an agent's tags hold none: filters
and bulk forms send tags joined by commas, where such a tag would read as two. One
stored before stays until it is taken off."""

from __future__ import annotations

from typing import Any

import pytest
from app.schemas.admin_check_schema import AdminCheckCreate, TagChange
from app.schemas.admin_job_schema import AdminJobChecks
from app.schemas.check_schema import BulkCheckCreateRequest, CheckCreate, CheckUpdate
from app.schemas.import_export_schema import CheckExport
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_agent, make_check
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

NEW = {"display_name": "c", "check_type": "ping", "target": "192.0.2.10"}
AGENT = "550e8400-e29b-41d4-a716-446655440000"
WAYS: dict[str, tuple[type[BaseModel], dict[str, Any], str]] = {
    "create": (CheckCreate, NEW, "tags"),
    "admin create": (AdminCheckCreate, {**NEW, "agent_id": AGENT}, "tags"),
    "update": (CheckUpdate, {}, "tags"),
    "bulk create": (BulkCheckCreateRequest, {"url": "http://192.0.2.10/"}, "tags"),
    "bulk replace": (TagChange, {}, "tags"),
    "bulk add": (TagChange, {}, "add_tags"),
    "import": (
        CheckExport,
        {"name": "c", "check_type": "ping", "target": "192.0.2.10"},
        "tags",
    ),
    "from a scan": (
        AdminJobChecks,
        {"kind": "ping", "agent_id": AGENT},
        "tags",
    ),
}


@pytest.mark.unit
@pytest.mark.parametrize("way", WAYS)
def test_a_new_tag_with_a_comma_is_refused(way: str) -> None:
    schema, fields, name = WAYS[way]
    schema.model_validate({**fields, name: ["eu", "prod"]})
    with pytest.raises(ValidationError, match="must not contain a comma"):
        schema.model_validate({**fields, name: ["eu,prod"]})


@pytest.mark.unit
def test_a_stored_one_can_be_taken_off() -> None:
    assert TagChange(remove_tags=["eu,prod"]).remove_tags == ["eu,prod"]


async def _stored(db: AsyncSession) -> Any:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="c", tags=["eu,prod", "x"])
    db.add(check)
    await db.flush()
    return check


@pytest.mark.integration
async def test_a_stored_one_survives_an_untouched_save(db: AsyncSession) -> None:
    check = await _stored(db)
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        saved = await forms._saved(db, web, check, "update")
    assert saved.tags == ["eu,prod", "x"]
    # Nothing is posted until check-form.js adds what was changed.
    assert "tags" not in dict(forms._posted(page.text))


@pytest.mark.integration
@pytest.mark.parametrize("path", ["update", "clone"])
async def test_the_form_never_splits_one(db: AsyncSession, path: str) -> None:
    """Changing the tags beside it, or cloning the check, is refused by name."""
    check = await _stored(db)
    form = "edit-form" if path == "update" else "clone-form"
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{check.id}/{form}")
        fields = forms._posted(page.text)
        if path == "update":
            fields += [("tags", "eu,prod"), ("tags", "x"), ("tags", "new")]
        status = await forms._save(web, check, path, fields)
    assert status in (400, 422)
    await db.refresh(check)
    assert check.tags == ["eu,prod", "x"]


@pytest.mark.integration
async def test_changed_tags_are_stored_each_as_it_is_posted(db: AsyncSession) -> None:
    check = await _stored(db)
    async with await forms._signed_in(db, "admin") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        fields = [*forms._posted(page.text), ("tags", "x"), ("tags", "new")]
        assert await forms._save(web, check, "update", fields) == 200
    await db.refresh(check)
    assert check.tags == ["x", "new"]
