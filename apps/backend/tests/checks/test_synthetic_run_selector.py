"""The check panel shows any recent run of a synthetic check: its outcome, steps,
metrics, screenshot and trace, from the run chosen in a labelled selector.

A run is opened through its own check alone, and a viewer reads its figures and never
a link to what the browser recorded.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.main import app
from app.models.check_artifact_model import CheckArtifact
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import CheckArtifactType
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


async def _sign_in(client: AsyncClient, db: AsyncSession, role: str) -> None:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, token = await AuthCoreService().create_session(db, user.id)
    client.cookies.set(settings.security.session_cookie_name, token)


async def _check(db: AsyncSession, check_type: str = "synthetic") -> Check:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type=check_type)
    db.add(check)
    await db.flush()
    return check


async def _run(
    db: AsyncSession,
    check: Check,
    minutes_ago: float,
    step: str,
    *,
    ok: bool = True,
    **result: Any,
) -> CheckResult:
    """A run whose one step is `step`, with a screenshot and a trace named for it."""
    fields: dict[str, Any] = {
        "success": ok,
        "error": None if ok else f"{step} failed",
        "metrics": json.dumps(
            {"synthetic": {"status": "success" if ok else "failed", "steps": [step]}}
        ),
        "agent_id": check.agent_id,
        **result,
    }
    row = make_check_result(
        check_id=check.id,
        timestamp=utc_now() - timedelta(minutes=minutes_ago),
        **fields,
    )
    db.add(row)
    await db.flush()
    for kind, content_type, suffix in (
        (CheckArtifactType.SCREENSHOT, "image/png", "png"),
        (CheckArtifactType.TRACE, "application/zip", "zip"),
    ):
        db.add(
            CheckArtifact(
                id=uuid4(),
                check_id=check.id,
                check_result_id=row.id,
                check_result_timestamp=row.timestamp,
                artifact_type=kind,
                content_type=content_type,
                filename=f"{step}.{suffix}",
                size_bytes=6,
                data=b"secret",
                created_at=row.timestamp,
                updated_at=row.timestamp,
            )
        )
    await db.flush()
    return row


async def _panel(client: AsyncClient, check: Check, **query: Any) -> Response:
    return await client.get(f"/check/{check.id}", params=query)


def _options(html: str) -> list[tuple[str, bool, str]]:
    """The run selector's options: value, whether selected, text."""
    select = re.search(r'<select[^>]*name="result_id".*?</select>', html, re.S)
    assert select, "no run selector in the panel"
    return [
        (value, " selected" in rest, " ".join(text.split()))
        for value, rest, text in re.findall(
            r'<option value="([^"]*)"([^>]*)>(.*?)</option>', select.group(0), re.S
        )
    ]


async def test_the_newest_run_is_shown_and_every_recent_one_offered(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    older = await _run(db, check, 20, "older-step", ok=False)
    await _run(db, check, 5, "newest-step")
    await _sign_in(client, db, "editor")

    html = (await _panel(client, check)).text

    options = _options(html)
    assert [value for value, _, _ in options] == ["", str(older.id)]
    assert "passed" in options[0][2] and "failed" in options[1][2]
    assert options[0][1] and not options[1][1]
    assert re.search(r'<label[^>]*for="run"', html)
    assert 'hx-include="#hours"' in html
    assert 'hx-include="#run"' in html
    assert "newest-step.png" in html and "older-step.png" not in html


async def test_a_chosen_run_shows_its_own_steps_screenshot_and_trace(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    older = await _run(db, check, 20, "older-step", ok=False)
    await _run(db, check, 5, "newest-step")
    await _sign_in(client, db, "editor")

    html = (await _panel(client, check, result_id=str(older.id))).text

    assert "older-step.png" in html and "older-step.zip" in html
    assert ">older-step failed</p>" in html
    assert "newest-step" not in html
    assert [value for value, chosen, _ in _options(html) if chosen] == [str(older.id)]


@pytest.mark.parametrize("default", ["1h", "4h", "12h"])
async def test_choosing_a_run_keeps_the_range_shown(
    client: AsyncClient, db: AsyncSession, default: str
) -> None:
    """The two selects are sent together, so the range one names what is shown, the
    default of the settings when it is none of its own too."""
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.set_setting(
        db, "general.default_chart_time_range", default
    )
    check = await _check(db)
    await _run(db, check, 5, "newest-step")
    await _sign_in(client, db, "editor")

    html = (await _panel(client, check)).text

    select = re.search(r'<select[^>]*name="hours".*?</select>', html, re.S)
    assert select
    chosen = re.findall(r'<option value="(\d+)" selected>(\w+)<', select.group(0))
    assert chosen == [(default.removesuffix("h"), default)]


async def test_another_checks_run_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    check, other = await _check(db), await _check(db)
    await _run(db, check, 5, "own-step")
    foreign = await _run(db, other, 5, "foreign-step")
    await _sign_in(client, db, "admin")

    refused = await _panel(client, check, result_id=str(foreign.id))
    unknown = await _panel(client, check, result_id=str(uuid4()))

    assert (refused.status_code, unknown.status_code) == (404, 404)
    assert "foreign-step" not in refused.text


async def test_a_viewer_reads_a_runs_figures_and_no_recording(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    older = await _run(db, check, 20, "older-step", ok=False)
    await _run(db, check, 5, "newest-step")
    await _sign_in(client, db, "viewer")

    html = (await _panel(client, check, result_id=str(older.id))).text

    assert len(_options(html)) == 2
    assert "Synthetic check failed" in html
    assert "older-step" not in html and "/artifacts/" not in html


async def test_a_failure_older_than_the_newest_runs_is_still_offered(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Runs every minute push an intermittent failure off the list of the newest."""
    check = await _check(db)
    failed = make_check_result(
        check_id=check.id,
        agent_id=check.agent_id,
        success=False,
        error="Timeout",
        timestamp=utc_now() - timedelta(minutes=200),
    )
    gone = make_check_result(
        check_id=check.id,
        agent_id=check.agent_id,
        success=False,
        timestamp=utc_now() - timedelta(hours=30),
    )
    db.add_all(
        [
            failed,
            gone,
            *(
                make_check_result(
                    check_id=check.id,
                    agent_id=check.agent_id,
                    timestamp=utc_now() - timedelta(minutes=minute),
                )
                for minute in range(1, 120)
            ),
        ]
    )
    await db.flush()
    await _sign_in(client, db, "editor")

    values = [value for value, _, _ in _options((await _panel(client, check)).text)]

    assert values[-1] == str(failed.id)
    assert str(gone.id) not in values
    assert len(values) == 51


async def test_a_run_outside_the_range_stays_chosen(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    old = await _run(db, check, 600, "old-step")
    await _run(db, check, 5, "newest-step")
    await _sign_in(client, db, "editor")

    html = (await _panel(client, check, hours=4, result_id=str(old.id))).text

    assert "old-step.png" in html
    assert [value for value, chosen, _ in _options(html) if chosen] == [str(old.id)]


async def test_a_run_without_metrics_is_shown_by_its_outcome(
    client: AsyncClient, db: AsyncSession
) -> None:
    """A run cut off at its timeout reports no steps; its outcome and what it
    recorded are still shown."""
    check = await _check(db)
    await _run(db, check, 5, "cut", ok=False, metrics=None, error="Timed out")
    await _sign_in(client, db, "editor")

    html = (await _panel(client, check, result_id="")).text

    assert len(_options(html)) == 1
    assert "Timed out" in html and "cut.png" in html


async def test_runs_of_several_agents_name_their_agent(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    other = make_agent()
    db.add(other)
    await db.flush()
    await _run(db, check, 9, "one")
    await _run(db, check, 5, "two", agent_id=other.id)
    await _sign_in(client, db, "editor")

    options = _options((await _panel(client, check)).text)

    assert other.agent_name in options[0][2]


async def test_a_check_of_another_type_offers_no_runs(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db, "http")
    await _run(db, check, 5, "plain")
    await _sign_in(client, db, "editor")

    response = await _panel(client, check)

    assert response.status_code == 200
    assert 'name="result_id"' not in response.text


async def test_runs_within_a_minute_are_told_apart(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    start = utc_now().replace(second=5) - timedelta(minutes=5)
    for nth in range(3):
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=check.agent_id,
                timestamp=start + timedelta(seconds=nth * 20),
            )
        )
    await db.flush()
    await _sign_in(client, db, "editor")

    options = _options((await _panel(client, check)).text)

    assert len({text.removesuffix(" · latest") for _, _, text in options}) == 3


async def test_an_id_an_agent_used_twice_names_the_newest(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    twice = uuid4()
    await _run(db, check, 20, "older-step", id=twice)
    await _run(db, check, 5, "newest-step", id=twice)
    await _sign_in(client, db, "editor")

    html = (await _panel(client, check)).text

    assert [(value, chosen) for value, chosen, _ in _options(html)] == [
        ("", True),
        (str(twice), False),
    ]


async def test_a_latency_that_is_no_figure_is_left_out(
    client: AsyncClient, db: AsyncSession
) -> None:
    check = await _check(db)
    await _run(db, check, 60 * 24 * 10, "odd", latency_ms=float("inf"))
    await _sign_in(client, db, "editor")

    response = await _panel(client, check, hours=4)

    assert response.status_code == 200
    assert "ms" not in _options(response.text)[0][2]
