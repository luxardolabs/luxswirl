"""The status a page shows of a finished job says what the job did not do.

A job that failed or skipped some of its entries shows its counts and first
errors, and the page is not reloaded over them; one that did everything asked
reloads the page as before.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.background.maintenance_handlers import register_all
from app.background.maintenance_worker import process_next_job
from app.core.config import settings
from app.core.rate_limit import limiter
from app.main import app
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus
from app.models.maintenance_job_model import MaintenanceJob
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_alert, make_check, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

pytestmark = pytest.mark.integration

RELOADS = "maintenanceJobDone"
ENTRY = {"name": "a", "check_type": "ping", "target": "127.0.0.1"}
UNKNOWN = str(uuid4())


@pytest_asyncio.fixture
async def user(worker_db) -> tuple[UUID, str, str]:
    """An admin: their id, a web session and an API token."""
    async with worker_db() as s:
        row = make_user(role="admin")
        s.add(row)
        await s.flush()
        _, session = await AuthCoreService().create_session(s, row.id)
        _, token = await ApiTokenCoreService.create_token(
            s, row.id, ApiTokenCreate(name="t", scopes=["*"])
        )
        await s.commit()
        return row.id, session, token


@pytest_asyncio.fixture
async def web(user: tuple[UUID, str, str]) -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
        headers={"HX-Request": "true"},
        cookies={settings.security.session_cookie_name: user[1]},
    ) as client:
        yield client
    limiter.reset()


async def _add(maker, *rows: Any) -> list[UUID]:
    async with maker() as s:
        s.add_all(rows)
        await s.commit()
        return [row.id for row in rows]


async def _ran(maker, web: AsyncClient) -> tuple[MaintenanceJob, str]:
    """Run the queued job: its row, and the status the page then shows."""
    register_all()
    assert await process_next_job()
    async with maker() as s:
        job = (await s.scalars(select(MaintenanceJob))).one()
    shown = await web.get(f"/maintenance/{job.id}/status")
    assert shown.status_code == 200
    return job, " ".join(shown.text.split())


async def _import(
    maker, web: AsyncClient, checks: list[Any], *existing: str
) -> tuple[MaintenanceJob, str]:
    (agent_id,) = await _add(maker, make_agent())
    if existing:
        await _add(
            maker, *(make_check(agent_id=agent_id, display_name=n) for n in existing)
        )
    sent = await web.post(
        f"/agents/{agent_id}/import",
        data={"mode": "merge"},
        files={"file": ("c.json", json.dumps({"checks": checks}).encode())},
    )
    assert sent.status_code == 200, sent.text
    return await _ran(maker, web)


def _params(kind: MaintenanceJobKind, agent_id: UUID, check_id: UUID) -> dict[str, Any]:
    ids = {"check_ids": [str(check_id), UNKNOWN]}
    match kind:
        case MaintenanceJobKind.BULK_CHECK_DELETE:
            return ids
        case MaintenanceJobKind.BULK_CHECK_TOGGLE:
            return {**ids, "action": "disable"}
        case MaintenanceJobKind.BULK_CHECK_MODIFY:
            return {**ids, "update_fields": {"interval_seconds": 300}}
        case MaintenanceJobKind.BULK_CHECK_CREATE:
            urls = [{"url": "https://127.0.0.1/"}, {"url": "carrier://pigeon"}]
            return {"agent_id": str(agent_id), "requests": urls}
    raise AssertionError(kind)


@pytest.mark.parametrize(
    ("kind", "says"),
    [
        (MaintenanceJobKind.BULK_CHECK_DELETE, "Deleted 1 of 2 check(s); 1 failed"),
        (MaintenanceJobKind.BULK_CHECK_TOGGLE, "Disabled 1 of 2 check(s); 1 failed"),
        (MaintenanceJobKind.BULK_CHECK_MODIFY, "Modified 1 of 2 check(s); 1 failed"),
        (MaintenanceJobKind.BULK_CHECK_CREATE, "Created 1 of 2 check(s); 1 failed"),
    ],
)
async def test_a_job_that_did_part_of_it_shows_its_counts_and_errors(
    worker_db, web: AsyncClient, user, kind: MaintenanceJobKind, says: str
) -> None:
    (agent_id,) = await _add(worker_db, make_agent())
    (check_id,) = await _add(worker_db, make_check(agent_id=agent_id))
    params = {**_params(kind, agent_id, check_id), "actor_is_admin": True}
    await _add(worker_db, MaintenanceJob(kind=kind, params=params, owner_id=user[0]))

    job, shown = await _ran(worker_db, web)

    assert job.status == MaintenanceJobStatus.DONE, job.error
    assert says in shown
    (error,) = (job.progress or {})["errors"]
    assert error.split("'")[0] in shown
    assert RELOADS not in shown
    assert "Reload the page" in shown


async def test_an_import_shows_the_entry_it_refused(
    worker_db, web: AsyncClient
) -> None:
    job, shown = await _import(
        worker_db, web, [ENTRY, {**ENTRY, "name": "broken", "check_type": "nope"}]
    )
    assert job.status == MaintenanceJobStatus.DONE
    assert "1 created, 0 updated; 1 failed" in shown
    assert "broken: check_type" in shown
    assert RELOADS not in shown


async def test_an_import_shows_what_it_skipped(worker_db, web: AsyncClient) -> None:
    _, shown = await _import(worker_db, web, [ENTRY, {**ENTRY, "name": "b"}], "b")
    assert "1 created, 0 updated, 1 skipped" in shown
    assert RELOADS not in shown


async def test_a_job_that_did_all_of_it_reloads_the_page(
    worker_db, web: AsyncClient
) -> None:
    _, shown = await _import(worker_db, web, [ENTRY])
    assert "Done. Imported 1 check(s): 1 created, 0 updated" in shown
    assert RELOADS in shown


async def test_a_job_that_did_none_of_it_shows_its_counts(
    worker_db, web: AsyncClient
) -> None:
    job, shown = await _import(
        worker_db, web, [{**ENTRY, "name": n, "check_type": "nope"} for n in "xy"]
    )
    assert job.status == MaintenanceJobStatus.FAILED
    assert "0 created, 0 updated; 2 failed" in shown
    assert "x: check_type" in shown and "y: check_type" in shown


# ── An entry named with a character no database or JSON holds ───────────────


@pytest.fixture
def quiet() -> Iterator[None]:
    """A log line holding a surrogate cannot reach the test report."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.usefixtures("quiet")
@pytest.mark.parametrize("name", ["a\x00b", "a\ud800b"], ids=["nul", "surrogate"])
@pytest.mark.parametrize("beside", [[], [ENTRY]], ids=["alone", "beside a good one"])
async def test_an_unstorable_name_is_its_entrys_error(
    worker_db, web: AsyncClient, user, name: str, beside: list[Any]
) -> None:
    job, shown = await _import(worker_db, web, [*beside, {**ENTRY, "name": name}])
    assert job.status == ("done" if beside else "failed")
    assert (job.progress or {})["failure_count"] == 1
    assert "a?b: name" in shown
    polled = await web.get(
        f"/api/v1/admin/maintenance-jobs/{job.id}",
        headers={"Authorization": f"Bearer {user[2]}"},
    )
    assert polled.status_code == 200, polled.text
    assert api_body(polled)["progress"]["failure_count"] == 1


async def test_a_check_made_without_its_parent_is_told_apart(
    worker_db, web: AsyncClient
) -> None:
    """Every entry was made: nothing failed, and the page still says what is left."""
    job, shown = await _import(worker_db, web, [{**ENTRY, "depends_on": "nowhere"}])

    assert job.status == "done"
    assert RELOADS not in shown
    said = " ".join(shown.split())
    assert "1 created, 0 updated; 1 not linked to the parent named" in said
    assert "failed" not in said
    assert "Imported, but not linked to the parent named:" in said
    assert "which this agent does not have; it depends on nothing" in said


async def test_only_the_first_checks_without_their_parent_are_kept(
    worker_db, web: AsyncClient
) -> None:
    entries = [{**ENTRY, "name": f"c-{n}", "depends_on": "nowhere"} for n in range(51)]
    job, shown = await _import(worker_db, web, entries)

    assert (job.progress or {})["parent_not_linked_count"] == 51
    assert "Only the first 50 are kept." in " ".join(shown.split())


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b'{"checks": [{"name": "caf\xe9"}]}',
        b'{"checks": ' + b"[" * 200_000,
        b'{"checks": [{"interval": ' + b"9" * 5000 + b"}]}",
    ],
    ids=["syntax", "latin-1", "deep", "long-number"],
)
async def test_a_file_that_cannot_be_read_is_refused(
    worker_db, web: AsyncClient, content: bytes
) -> None:
    (agent_id,) = await _add(worker_db, make_agent())
    sent = await web.post(
        f"/agents/{agent_id}/import",
        data={"mode": "merge"},
        files={"file": ("c.json", content)},
    )
    assert sent.status_code == 400, sent.text[:300]
    assert "Invalid JSON file" in sent.text


# ── An alert deleted after the modify that gives it was queued ──────────────


@pytest.mark.parametrize("interval", [300, None], ids=["and an interval", "alone"])
async def test_an_alert_deleted_meanwhile_undoes_nothing_else(
    worker_db, web: AsyncClient, user, interval: int | None
) -> None:
    (agent_id,) = await _add(worker_db, make_agent())
    (check_id, alert_id) = await _add(
        worker_db, make_check(agent_id=agent_id, interval_seconds=60), make_alert()
    )
    fields = {"interval": str(interval)} if interval else {}
    sent = await web.post(
        "/checks/bulk-modify",
        data={
            "select_all": "false",
            "check_ids": str(check_id),
            "alert_id": str(alert_id),
            **fields,
        },
    )
    assert sent.status_code == 200, sent.text
    async with worker_db() as s:
        alert = await s.get(Alert, alert_id)
        await s.delete(alert)
        await s.commit()

    job, shown = await _ran(worker_db, web)

    assert f"Alert {alert_id} no longer exists; it was not assigned" in shown
    assert job.status == ("done" if interval else "failed")
    assert RELOADS not in shown
    async with worker_db() as s:
        check = await s.get(Check, check_id)
        assert check is not None
        assert check.interval_seconds == (interval or 60)


async def _shown(maker, web: AsyncClient, owner: UUID, **fields: Any) -> str:
    (job_id,) = await _add(
        maker,
        MaintenanceJob(
            kind=MaintenanceJobKind.BULK_CHECK_DELETE,
            params={"check_ids": []},
            owner_id=owner,
            **fields,
        ),
    )
    page = await web.get(f"/maintenance/{job_id}/status")
    assert page.status_code == 200, page.text[:300]
    return " ".join(page.text.split())


async def test_a_running_job_shows_how_far_it_is(
    worker_db, web: AsyncClient, user
) -> None:
    shown = await _shown(
        worker_db,
        web,
        user[0],
        status=MaintenanceJobStatus.RUNNING,
        progress={"message": "Deleting checks", "processed": 3, "total": 7},
    )

    assert "Deleting checks (3 / 7)" in shown


async def test_a_job_with_more_errors_than_are_kept_says_so(
    worker_db, web: AsyncClient, user
) -> None:
    shown = await _shown(
        worker_db,
        web,
        user[0],
        status=MaintenanceJobStatus.DONE,
        progress={
            "message": "Deleted 0 of 60 check(s); 60 failed",
            "failure_count": 60,
            "errors": ["first", "second"],
        },
    )

    assert "Only the first 2 errors are kept." in shown
