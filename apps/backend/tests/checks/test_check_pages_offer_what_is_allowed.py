"""The check pages offer a reader only what the server lets them do, and refuse at
once what a background job would only spare."""

from __future__ import annotations

import html

import pytest
from app.models.check_model import Check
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


async def _chain(db: AsyncSession) -> dict[str, Check]:
    """switch, hypervisor and a VM under it, with a script under each of the last two."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    made: dict[str, Check] = {}
    for name, above in (
        ("switch", None),
        ("hypervisor", "switch"),
        ("vm", "hypervisor"),
        ("host-script", "hypervisor"),
        ("vm-script", "vm"),
    ):
        made[name] = make_check(
            agent_id=agent.id,
            display_name=name,
            check_type="synthetic" if "script" in name else "ping",
            depends_on_check_id=made[above].id if above else None,
        )
        db.add(made[name])
        await db.flush()
    return made


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
async def test_a_chain_is_anyones_to_read_and_an_editors_to_change(
    db: AsyncSession, role: str
) -> None:
    checks = await _chain(db)
    middle, leaf = checks["hypervisor"], checks["vm-script"]
    async with await forms._signed_in(db, role) as web:
        page = " ".join((await web.get(f"/check/{middle.id}")).text.split())
        script = " ".join((await web.get(f"/check/{leaf.id}")).text.split())
        panel = await web.get(f"/checks/{middle.id}/dependents")

    assert "Depends on: switch" in page
    assert "2 dependents (3 in all)" in page
    edits = role != "viewer"
    # The two that go up with a delete are counted, the script an editor may not
    # detach by hand included: the delete moves it all the same.
    assert ("Dependents that move up: 2 to 'switch'." in html.unescape(page)) == edits
    assert (f'hx-get="/checks/{middle.id}/dependents"' in page) == edits
    # A script that has a parent can be one too, by the hand of any editor.
    assert (f'hx-get="/checks/{leaf.id}/dependents"' in script) == edits
    assert ("Click again to delete." in script) is False

    assert (panel.status_code == 200) == edits
    if not edits:
        assert "vm" not in panel.text
        return
    listed = {
        name for name, each in checks.items() if f'value="{each.id}"' in panel.text
    }
    if role == "admin":
        assert listed == {"vm", "host-script", "vm-script"}
        assert "Depends on vm now" in panel.text
        assert "Not listed here" not in panel.text
    else:
        assert listed == {"vm"}
        assert "Not listed here, and kept: 1" in panel.text
        assert "script" not in panel.text


async def test_an_editors_save_in_a_chain_keeps_the_script_and_moves_the_branch(
    db: AsyncSession,
) -> None:
    """The VM goes to the switch with what depends on it; the script the panel only
    counted stays where it is."""
    checks = await _chain(db)
    async with await forms._signed_in(db, "editor") as web:
        saved = await web.post(
            f"/checks/{checks['switch'].id}/dependents",
            data={
                "dependent_ids": [str(checks[n].id) for n in ("hypervisor", "vm")],
                "shown_dependent_ids": [str(checks["hypervisor"].id)],
            },
        )
        emptied = await web.post(
            f"/checks/{checks['hypervisor'].id}/dependents",
            data={"shown_dependent_ids": []},
        )
    assert (saved.status_code, emptied.status_code) == (200, 200), saved.text[:300]
    names = {check.id: name for name, check in checks.items()}
    for check in checks.values():
        await db.refresh(check)
    assert {
        name: names.get(check.depends_on_check_id) for name, check in checks.items()
    } == {
        "switch": None,
        "hypervisor": "switch",
        "vm": "switch",
        "host-script": "hypervisor",
        "vm-script": "vm",
    }
