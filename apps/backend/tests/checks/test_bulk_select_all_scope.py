"""A bulk action from the Status page acts on the checks the page lists.

"Select all N checks" is resolved on the server by the page's own query, from the
page's own filters, and does nothing when it cannot be the N shown: other checks
now, no count or digest, a filter it does not know, or more than one action takes.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_model import Check
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.check_bulk_form_schema import CheckSelectionForm
from app.services.core.auth_core_service import AuthCoreService
from app.services.views import checks_view_service
from app.web.routers.status_router import status_page
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ACTION, MODIFY = "/checks/bulk-action", "/checks/bulk-modify"
ACTS = {
    "delete": (ACTION, "bulk-action-form", {"action": "delete"}),
    "disable": (ACTION, "bulk-action-form", {"action": "disable"}),
    "modify": (MODIFY, "bulk-modify-form", {"interval": "300"}),
}
# An id nothing has.
NOBODY = "00000000-0000-4000-8000-000000000001"
LISTED = {"alpha-1", "alpha-2", "other-1", "other-2"}


@pytest_asyncio.fixture
async def editor(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    user = make_user(role="editor")
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"HX-Request": "true"},
        cookies={settings.security.session_cookie_name: token},
    ) as client:
        yield client
    limiter.reset()


@pytest_asyncio.fixture
async def fleet(db: AsyncSession) -> dict[str, UUID]:
    """Five checks by name, one of them on an archived agent, which no page lists."""
    a = make_agent()
    b = make_agent(tags=["edge"])
    gone = make_agent(approval_status="archived")
    db.add_all([a, b, gone])
    await db.flush()
    checks = [
        make_check(agent_id=a.id, display_name="alpha-1", check_type="ping"),
        make_check(agent_id=a.id, display_name="alpha-2", check_type="ping"),
        make_check(
            agent_id=a.id, display_name="other-1", check_type="tcp", tags=["keep"]
        ),
        make_check(agent_id=b.id, display_name="other-2", check_type="tcp"),
        make_check(agent_id=gone.id, display_name="archived-1", check_type="tcp"),
    ]
    db.add_all(checks)
    await db.flush()
    db.add(make_check_result(check_id=checks[0].id, agent_id=a.id, success=False))
    await db.flush()
    return {check.display_name: check.id for check in checks} | {"agent-b": b.id}


async def _form(client: AsyncClient, form_id: str, query: str = "") -> dict[str, str]:
    """The fields the page's form posts, as the page filled them in."""
    page = await client.get(f"/dashboard?per_page=10&{query}")
    assert page.status_code == 200
    form = re.search(rf'<form id="{form_id}".*?</form>', page.text, re.DOTALL)
    assert form is not None
    fields = {}
    for tag in re.findall(r"<(?:input|select)\b[^>]*>", form[0], re.DOTALL):
        name = re.search(r'\bname="([^"]*)"', tag)
        value = re.search(r'\bvalue="([^"]*)"', tag)
        if name:
            fields[name[1]] = value[1] if value else ""
    return fields


async def _jobs(db: AsyncSession) -> list[MaintenanceJob]:
    return list((await db.scalars(select(MaintenanceJob))).all())


async def _select_all(
    client: AsyncClient, act: str, query: str = "", **changed: str
) -> Response:
    url, form_id, asked = ACTS[act]
    fields = await _form(client, form_id, query)
    return await client.post(
        url, data=fields | {"select_all": "true"} | asked | changed
    )


@pytest.mark.parametrize("act", ACTS)
@pytest.mark.parametrize(
    ("query", "shown"),
    [
        ("", LISTED),
        ("tags=keep", {"other-1"}),
        ("tags=edge", {"other-2"}),
        ("search=alpha", {"alpha-1", "alpha-2"}),
        ("check_type=ping", {"alpha-1", "alpha-2"}),
        ("status=down", {"alpha-1"}),
        ("status=unknown", LISTED - {"alpha-1"}),
        ("agent_id=AGENT_B", {"other-2"}),
        ("check_type=ping&search=alpha-2", {"alpha-2"}),
    ],
)
async def test_select_all_is_the_checks_the_page_lists(
    db: AsyncSession,
    editor: AsyncClient,
    fleet: dict[str, UUID],
    act: str,
    query: str,
    shown: set[str],
) -> None:
    query = query.replace("AGENT_B", str(fleet["agent-b"]))
    answer = await _select_all(editor, act, query)
    assert answer.status_code == 200, answer.text[:300]
    (job,) = await _jobs(db)
    assert set(job.params["check_ids"]) == {str(fleet[name]) for name in shown}


@pytest.mark.parametrize("act", ACTS)
@pytest.mark.parametrize(
    ("changed", "says"),
    [
        ({"expected_count": "3"}, "2 match now"),
        ({"expected_count": ""}, "showed no count"),
        ({"expected_digest": ""}, "not the same ones"),
        ({"filter_owner": "me"}, None),
        ({"tag": ""}, None),  # what a page of an older release posts
        ({"filter_status": "sideways"}, None),
        ({"filter_check_type": "carrier-pigeon"}, None),
        ({"filter_agent_id": "not-an-id"}, None),
    ],
    ids=str,
)
async def test_a_selection_that_is_not_the_one_shown_does_nothing(
    db: AsyncSession,
    editor: AsyncClient,
    fleet: dict[str, UUID],
    act: str,
    changed: dict[str, str],
    says: str | None,
) -> None:
    answer = await _select_all(editor, act, "search=alpha", **changed)
    assert answer.status_code == 422
    if says:
        assert says in answer.headers["HX-Trigger"]
    assert await _jobs(db) == []


@pytest.mark.parametrize("act", ACTS)
@pytest.mark.parametrize("changed", [False, True])
async def test_as_many_other_checks_are_not_the_ones_the_page_counted(
    db: AsyncSession,
    editor: AsyncClient,
    fleet: dict[str, UUID],
    act: str,
    changed: bool,
) -> None:
    """The one check down recovers as another fails: still one check down."""
    url, form_id, asked = ACTS[act]
    fields = await _form(editor, form_id, "status=down")
    if changed:
        agent_id = await db.scalar(
            select(Check.agent_id).where(Check.id == fleet["alpha-1"])
        )
        for name in ("alpha-1", "alpha-2"):
            db.add(
                make_check_result(
                    check_id=fleet[name], agent_id=agent_id, success=name == "alpha-1"
                )
            )
        await db.flush()
    answer = await editor.post(url, data=fields | {"select_all": "true"} | asked)
    taken = [job.params["check_ids"] for job in await _jobs(db)]
    if changed:
        assert answer.status_code == 422
        assert "not the same ones" in answer.headers["HX-Trigger"]
        assert taken == []
    else:
        assert answer.status_code == 200
        assert taken == [[str(fleet["alpha-1"])]]


async def test_every_page_carries_the_digest_of_the_whole_list(
    db: AsyncSession, editor: AsyncClient, fleet: dict[str, UUID]
) -> None:
    """Whatever page it is on, and one past the last, which lists no check."""
    agent_id = await db.scalar(
        select(Check.agent_id).where(Check.id == fleet["alpha-1"])
    )
    db.add_all(
        make_check(agent_id=agent_id, display_name=f"more-{n:02}", check_type="ping")
        for n in range(8)
    )
    await db.flush()
    names = LISTED | {f"more-{n:02}" for n in range(8)}
    seen: list[str] = []
    digests = set()
    for page in (1, 2, 3):
        text = (await editor.get(f"/dashboard?per_page=10&page={page}")).text
        rows = text.split('id="check-rows"')[1]
        seen += [name for name in names if name in rows]
        assert "Checks (12)" in text
        fields = await _form(editor, "bulk-action-form", f"page={page}")
        digests.add(fields["expected_digest"])
        if page == 3:
            assert "No checks found" in rows
    assert sorted(seen) == sorted(names)
    assert len(digests) == 1 and digests != {""}


@pytest.mark.parametrize("act", ACTS)
async def test_more_checks_than_one_action_takes_are_refused(
    db: AsyncSession,
    editor: AsyncClient,
    fleet: dict[str, UUID],
    act: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checks_view_service, "BULK_MAX", 3)
    answer = await _select_all(editor, act)
    assert answer.status_code == 422
    assert "at most 3 checks and 4 are selected" in answer.headers["HX-Trigger"]
    assert await _jobs(db) == []


@pytest.mark.parametrize("act", ACTS)
async def test_no_check_selected_is_refused(
    db: AsyncSession, editor: AsyncClient, act: str
) -> None:
    url, _, asked = ACTS[act]
    answer = await editor.post(url, data={"select_all": "false", **asked})
    assert answer.status_code == 422
    assert await _jobs(db) == []


async def test_an_unknown_action_is_refused(
    db: AsyncSession, editor: AsyncClient, fleet: dict[str, UUID]
) -> None:
    answer = await editor.post(
        ACTION,
        data={
            "action": "vaporize",
            "select_all": "false",
            "check_ids": str(fleet["alpha-1"]),
        },
    )
    assert answer.status_code == 422
    kept = await db.scalar(select(Check).where(Check.id == fleet["alpha-1"]))
    assert kept is not None and kept.enabled


@pytest.mark.parametrize("form_id", ["bulk-action-form", "bulk-modify-form"])
async def test_both_forms_post_every_filter_the_page_takes(
    db: AsyncSession, editor: AsyncClient, form_id: str
) -> None:
    """A filter added to the page and not to the forms would widen "Select all"."""
    taken = set(inspect.signature(status_page).parameters)
    # `error` says why a role check sent the person here: it narrows no list.
    filters = taken - {"request", "db", "current_user", "page", "per_page", "error"}
    named = {f"filter_{name}" for name in filters}

    fields = set(CheckSelectionForm.model_fields)
    assert {name for name in fields if name.startswith("filter_")} == named
    assert named <= set(await _form(editor, form_id))


async def test_the_rows_a_bulk_disable_swaps_in_are_the_pages(
    editor: AsyncClient, fleet: dict[str, UUID]
) -> None:
    fields = await _form(editor, "bulk-action-form", "search=alpha")
    answer = await editor.post(
        ACTION,
        data=fields
        | {
            "action": "disable",
            "select_all": "false",
            "check_ids": str(fleet["alpha-1"]),
        },
    )
    assert answer.status_code == 200
    assert "alpha-1" in answer.text and "alpha-2" in answer.text
    assert "other-1" not in answer.text


# ── What a Modify asks ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("label", "value", "field"),
    [
        ("Interval (s)", 300, "interval_seconds"),
        ("Timeout (s)", 20, "timeout_seconds"),
        ("Retries", 0, "retry_attempts"),
    ],
)
async def test_each_field_of_the_modify_panel_reaches_the_job(
    db: AsyncSession,
    editor: AsyncClient,
    fleet: dict[str, UUID],
    label: str,
    value: int,
    field: str,
) -> None:
    page = (await editor.get("/dashboard")).text
    named = re.search(
        rf'<label for="([^"]+)"[^>]*>{re.escape(label)}</label>.*?'
        r'<input id="\1" name="([^"]+)"',
        page,
        re.DOTALL,
    )
    assert named is not None
    asked = {"interval": "", named[2]: str(value)}
    answer = await _select_all(editor, "modify", **asked)
    assert answer.status_code == 200, answer.text[:300]
    (job,) = await _jobs(db)
    assert job.params["update_fields"] == {field: value}


@pytest.mark.parametrize(
    "asked",
    [
        {"interval": "90000"},
        {"timeout": "0"},
        {"retry_attempts": "11"},
        {"alert_id": NOBODY},
        {"agent_id": NOBODY},
        {},
    ],
    ids=str,
)
async def test_a_modify_the_admin_api_refuses_is_refused(
    db: AsyncSession, editor: AsyncClient, fleet: dict[str, UUID], asked: dict[str, str]
) -> None:
    answer = await editor.post(
        MODIFY,
        data={"select_all": "false", "check_ids": str(fleet["other-1"]), **asked},
    )
    assert answer.status_code in (404, 422)
    assert await _jobs(db) == []
