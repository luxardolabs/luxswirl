"""Checks on the admin API: addressed by id, paged, written only by editors.

A viewer reads checks without the secrets the web UI's edit form holds:
the database password and the synthetic script. Writes keep every rule the
web UI keeps (SSRF, synthetic is admin-only), because both go through the
same core service.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.alert_core_service import AlertCoreService
from app.services.core.api_token_core_service import ApiTokenCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_alert, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"
DSN = "postgresql://monitor:s3cret-pw@db.internal:5432/app"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _as(db: AsyncSession, role: str) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _agent(db: AsyncSession):
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent


async def _check(db: AsyncSession, agent, **overrides):
    check = make_check(agent_id=agent.id, **overrides)
    db.add(check)
    await db.flush()
    return check


async def test_the_list_is_one_page_in_the_envelope(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    agent = await _agent(db)
    for n in range(3):
        await _check(db, agent, display_name=f"page-{n}")

    first = await client.get(
        CHECKS, params={"agent_id": str(agent.id), "per_page": 2}, headers=viewer
    )

    assert first.status_code == 200
    body = api_body(first)
    assert (body["total"], body["page"], body["per_page"]) == (3, 1, 2)
    assert (body["total_pages"], body["has_next"]) == (2, True)
    assert len(body["items"]) == 2
    second = await client.get(
        CHECKS,
        params={"agent_id": str(agent.id), "per_page": 2, "page": 2},
        headers=viewer,
    )
    assert api_body(second)["has_next"] is False
    names = {c["display_name"] for c in body["items"] + api_body(second)["items"]}
    assert names == {"page-0", "page-1", "page-2"}


async def test_the_list_filters_by_type_and_search(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    agent = await _agent(db)
    await _check(
        db,
        agent,
        display_name="web-front",
        check_type="http",
        target="https://a.example",
    )
    await _check(db, agent, display_name="db-ping", check_type="ping")

    by_type = await client.get(
        CHECKS, params={"agent_id": str(agent.id), "check_type": "http"}, headers=viewer
    )
    by_search = await client.get(
        CHECKS, params={"agent_id": str(agent.id), "search": "db-"}, headers=viewer
    )

    assert [c["display_name"] for c in api_body(by_type)["items"]] == ["web-front"]
    assert [c["display_name"] for c in api_body(by_search)["items"]] == ["db-ping"]


@pytest.mark.parametrize(
    "params", [{"per_page": 201}, {"page": 0}, {"check_type": "nope"}]
)
async def test_a_bad_list_query_is_refused(
    db: AsyncSession, client: AsyncClient, params: dict
) -> None:
    viewer = await _as(db, "viewer")
    assert (await client.get(CHECKS, params=params, headers=viewer)).status_code == 422


async def test_an_unknown_check_is_not_found(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    response = await client.get(f"{CHECKS}/{uuid4()}", headers=viewer)
    assert response.status_code == 404


async def test_a_viewer_never_sees_a_database_password_or_a_script(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    editor = await _as(db, "editor")
    agent = await _agent(db)
    pg = await _check(
        db, agent, check_type="postgres", target="db.internal", connection_string=DSN
    )
    script = await _check(
        db,
        agent,
        check_type="synthetic",
        target="https://a.example",
        script_code="secret_script()",
    )

    seen = api_body(await client.get(f"{CHECKS}/{pg.id}", headers=viewer))
    listed = (
        await client.get(CHECKS, params={"agent_id": str(agent.id)}, headers=viewer)
    ).text
    hidden = api_body(await client.get(f"{CHECKS}/{script.id}", headers=viewer))

    assert seen["connection_string"] == "postgresql://db.internal:5432"
    assert "s3cret-pw" not in listed and "secret_script" not in listed
    assert hidden["script_code"] is None
    full = api_body(await client.get(f"{CHECKS}/{pg.id}", headers=editor))
    assert full["connection_string"] == DSN


async def test_a_viewer_reads_a_query_and_a_description_masked(
    db: AsyncSession, client: AsyncClient
) -> None:
    """SQL can carry a connection string (dblink), and a description is an
    operator's free text: a viewer reads both through the credential mask."""
    viewer = await _as(db, "viewer")
    editor = await _as(db, "editor")
    agent = await _agent(db)
    query = "SELECT * FROM dblink('host=h user=u password=s3cret-pw', 'SELECT 1')"
    description = "reads app as monitor, password=s3cret-pw"
    pg = await _check(
        db,
        agent,
        check_type="postgres",
        target="db.internal",
        connection_string=DSN,
        check_config={"query": query},
        description=description,
    )

    seen = api_body(await client.get(f"{CHECKS}/{pg.id}", headers=viewer))
    listed = (
        await client.get(CHECKS, params={"agent_id": str(agent.id)}, headers=viewer)
    ).text
    full = api_body(await client.get(f"{CHECKS}/{pg.id}", headers=editor))

    assert seen["query"].startswith("SELECT * FROM dblink(")
    assert "s3cret-pw" not in seen["query"]
    assert "s3cret-pw" not in seen["description"]
    assert "s3cret-pw" not in listed
    assert full["query"] == query
    assert full["description"] == description


async def test_a_viewer_cannot_write(db: AsyncSession, client: AsyncClient) -> None:
    viewer = await _as(db, "viewer")
    agent = await _agent(db)
    check = await _check(db, agent)
    body = {
        "agent_id": str(agent.id),
        "display_name": "x",
        "check_type": "ping",
        "target": "127.0.0.1",
    }

    refused = [
        await client.post(CHECKS, json=body, headers=viewer),
        await client.patch(
            f"{CHECKS}/{check.id}", json={"display_name": "y"}, headers=viewer
        ),
        await client.delete(f"{CHECKS}/{check.id}", headers=viewer),
        await client.post(f"{CHECKS}/{check.id}/clone", headers=viewer),
        await client.post(f"{CHECKS}/{check.id}/disable", headers=viewer),
    ]

    assert [r.status_code for r in refused] == [403] * 5


async def test_an_editor_creates_changes_clones_toggles_and_deletes_a_check(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    agent = await _agent(db)

    created = await client.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "api-made",
            "check_type": "ping",
            "target": "127.0.0.1",
        },
        headers=editor,
    )
    assert created.status_code == 201, created.text
    check_id = api_body(created)["id"]
    assert api_body(created)["agent_id"] == str(agent.id)

    changed = await client.patch(
        f"{CHECKS}/{check_id}", json={"display_name": "renamed"}, headers=editor
    )
    assert changed.status_code == 200 and api_body(changed)["display_name"] == "renamed"

    off = await client.post(f"{CHECKS}/{check_id}/disable", headers=editor)
    on = await client.post(f"{CHECKS}/{check_id}/enable", headers=editor)
    assert (api_body(off)["enabled"], api_body(on)["enabled"]) == (False, True)

    clone = await client.post(
        f"{CHECKS}/{check_id}/clone", json={"display_name": "copy"}, headers=editor
    )
    assert clone.status_code == 201, clone.text
    assert api_body(clone)["id"] != check_id
    assert (api_body(clone)["display_name"], api_body(clone)["agent_id"]) == (
        "copy",
        str(agent.id),
    )

    gone = await client.delete(f"{CHECKS}/{check_id}", headers=editor)
    assert gone.status_code == 204
    assert (await client.get(f"{CHECKS}/{check_id}", headers=editor)).status_code == 404


async def test_a_check_for_an_unknown_agent_is_not_found(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    response = await client.post(
        CHECKS,
        json={
            "agent_id": str(uuid4()),
            "display_name": "x",
            "check_type": "ping",
            "target": "127.0.0.1",
        },
        headers=editor,
    )
    assert response.status_code == 404


async def test_the_api_refuses_what_the_ssrf_policy_refuses(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    agent = await _agent(db)
    response = await client.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "meta",
            "check_type": "http",
            "target": "http://169.254.169.254/latest/meta-data/",
        },
        headers=editor,
    )
    assert response.status_code in (400, 422), response.text


async def test_only_an_admin_writes_a_synthetic_check(
    db: AsyncSession, client: AsyncClient
) -> None:
    editor = await _as(db, "editor")
    agent = await _agent(db)
    response = await client.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "flow",
            "check_type": "synthetic",
            "target": "https://a.example",
            "script_code": "await page.goto(target)",
        },
        headers=editor,
    )
    assert response.status_code == 403


async def test_an_editor_clones_a_check_that_has_a_global_alert(
    db: AsyncSession, client: AsyncClient
) -> None:
    """The clone holds the global alert once and the source's own alert."""
    editor = await _as(db, "editor")
    agent = await _agent(db)
    global_alert = make_alert(is_global=True)
    own_alert = make_alert()
    db.add_all([global_alert, own_alert])
    await db.flush()
    created = await client.post(
        CHECKS,
        json={
            "agent_id": str(agent.id),
            "display_name": "watched",
            "check_type": "ping",
            "target": "127.0.0.1",
        },
        headers=editor,
    )
    assert created.status_code == 201, created.text
    source_id = api_body(created)["id"]
    await AlertCoreService.add_check(db, own_alert.id, UUID(source_id))

    clone = await client.post(
        f"{CHECKS}/{source_id}/clone", json={"display_name": "copy"}, headers=editor
    )

    assert clone.status_code == 201, clone.text
    alert_ids = await AlertCoreService.get_alert_ids_for_check(
        db, UUID(api_body(clone)["id"])
    )
    assert sorted(alert_ids) == sorted([global_alert.id, own_alert.id])


# ── A list filter no stored value can hold ───────────────────────────────────


@pytest.mark.parametrize(
    ("path", "param"),
    [
        (CHECKS, "tag"),
        (CHECKS, "search"),
        ("/api/v1/admin/agents", "search"),
        ("/api/v1/admin/users", "search"),
        ("/api/v1/admin/notification-logs", "search"),
    ],
)
@pytest.mark.parametrize("value", ["a\x00b", "a\x1bb", "a‮b"])
async def test_a_control_character_in_a_list_filter_is_refused(
    db: AsyncSession, client: AsyncClient, path: str, param: str, value: str
) -> None:
    admin = await _as(db, "admin")

    resp = await client.get(path, params={param: value}, headers=admin)

    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize(
    ("path", "param"),
    [
        (CHECKS, "tag"),
        (CHECKS, "search"),
        ("/api/v1/admin/agents", "search"),
        ("/api/v1/admin/users", "search"),
        ("/api/v1/admin/notification-logs", "search"),
    ],
)
async def test_a_blank_list_filter_is_no_filter(
    db: AsyncSession, client: AsyncClient, path: str, param: str
) -> None:
    """A form's blank field (`?search=`) is no filter, not a length check on None."""
    admin = await _as(db, "admin")

    resp = await client.get(path, params={param: ""}, headers=admin)

    assert resp.status_code == 200, resp.text


# Names a check stores and people write: a ZWJ emoji sequence, a ZWNJ in
# Persian, a soft hyphen. Each holds a format (Cf) character.
STORED_NAMES = {
    "zwj-emoji": "web \U0001f469\u200d\U0001f4bb",
    "zwnj-persian": "می\u200cخواهم",
    "soft-hyphen": "data\u00adbase",
}


@pytest.mark.parametrize("name", list(STORED_NAMES.values()), ids=list(STORED_NAMES))
async def test_a_search_for_a_stored_name_finds_it(
    db: AsyncSession, client: AsyncClient, name: str
) -> None:
    viewer = await _as(db, "viewer")
    admin = await _as(db, "admin")
    agent = await _agent(db)
    await _check(db, agent, display_name=name)

    exact = await client.get(
        CHECKS, params={"agent_id": str(agent.id), "search": name}, headers=viewer
    )
    others = [
        await client.get(path, params={"search": name}, headers=admin)
        for path in (
            "/api/v1/admin/agents",
            "/api/v1/admin/users",
            "/api/v1/admin/notification-logs",
        )
    ]

    assert exact.status_code == 200, exact.text
    assert [c["display_name"] for c in api_body(exact)["items"]] == [name]
    for resp in others:
        assert resp.status_code == 200, resp.text


async def test_a_plain_tag_filter_still_lists(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    agent = await _agent(db)
    await _check(db, agent, display_name="tagged", tags=["edge-01"])

    resp = await client.get(
        CHECKS, params={"agent_id": str(agent.id), "tag": "edge-01"}, headers=viewer
    )

    assert resp.status_code == 200, resp.text
    assert [c["display_name"] for c in api_body(resp)["items"]] == ["tagged"]
