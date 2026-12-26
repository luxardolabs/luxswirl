"""The check pages offer a reader only what the server lets them do, and refuse at
once what a background job would only spare."""

from __future__ import annotations

import pytest
from app.models.maintenance_job_model import MaintenanceJob
from checks import test_check_forms_save_what_they_show as forms
from fixtures.factories import make_agent, make_check
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("role", "check_type", "status"),
    [
        ("editor", "ping", 200),
        ("editor", "synthetic", 403),
        ("admin", "synthetic", 200),
    ],
)
async def test_a_synthetic_checks_delete_is_queued_for_an_admin_alone(
    db: AsyncSession, role: str, check_type: str, status: int
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, check_type=check_type, target="https://192.0.2.10/"
    )
    db.add(check)
    await db.flush()
    async with await forms._signed_in(db, role) as web:
        answer = await web.delete(f"/checks/{check.id}", headers={"HX-Request": "true"})
    queued = await db.scalar(select(func.count()).select_from(MaintenanceJob))
    assert (answer.status_code, queued) == (status, int(status == 200))


@pytest.mark.parametrize("role", ["editor", "admin"])
async def test_only_an_admin_is_offered_a_synthetic_dependent(
    db: AsyncSession, role: str
) -> None:
    """One that depends on the check already is counted, and a save leaves it."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    parent = make_check(agent_id=agent.id, display_name="gateway")
    db.add(parent)
    await db.flush()
    script = make_check(
        agent_id=agent.id,
        display_name="script",
        check_type="synthetic",
        depends_on_check_id=parent.id,
    )
    db.add(script)
    await db.flush()
    async with await forms._signed_in(db, role) as web:
        panel = (await web.get(f"/checks/{parent.id}/dependents")).text
        assert (f'value="{script.id}"' in panel) == (role == "admin")
        assert ("Not listed here, and kept: 1" in panel) == (role == "editor")
        listed = [str(script.id)] if role == "admin" else []
        saved = await web.post(
            f"/checks/{parent.id}/dependents", data={"shown_dependent_ids": listed}
        )
    assert saved.status_code == 200, saved.text[:300]
    await db.refresh(script)
    assert (script.depends_on_check_id is None) == (role == "admin")


@pytest.mark.parametrize("dependents", [0, 1])
@pytest.mark.parametrize("role", ["editor", "viewer"])
async def test_only_an_editor_is_offered_the_dependents_panel(
    db: AsyncSession, role: str, dependents: int
) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, display_name="gateway")
    db.add(check)
    await db.flush()
    if dependents:
        db.add(
            make_check(
                agent_id=agent.id, display_name="nas", depends_on_check_id=check.id
            )
        )
        await db.flush()
    async with await forms._signed_in(db, role) as web:
        page = await web.get(f"/check/{check.id}")
    assert page.status_code == 200, page.text[:300]
    offered = f'hx-get="/checks/{check.id}/dependents"' in page.text
    assert offered == (role == "editor")
    # How many depend on it is anyone's to read.
    assert ("1 dependent" in " ".join(page.text.split())) == bool(dependents)
