"""A history or summary read since a moment, a history held to as many points as its
reader takes, and what a viewer sees of a synthetic result, on the admin API."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.main import app
from app.models.check_artifact_model import CheckArtifact
from app.models.enum_model import ArtifactContentType, CheckArtifactType
from app.schemas.api_token_schema import ApiTokenCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from fixtures.envelope import api_body
from fixtures.factories import make_check_result, make_user, setup_agent_with_check
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

CHECKS = "/api/v1/admin/checks"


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


async def _check_with_results(
    db: AsyncSession, minutes_ago: list[float], now: datetime
) -> str:
    agent, check = await setup_agent_with_check(db)
    db.add_all(
        make_check_result(
            check_id=check.id,
            agent_id=agent.id,
            timestamp=now - timedelta(minutes=minutes),
        )
        for minutes in minutes_ago
    )
    await db.flush()
    return str(check.id)


async def test_since_takes_the_place_of_hours(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    now = utc_now()
    check_id = await _check_with_results(db, [2, 8, 50, 90], now)
    since = (now - timedelta(minutes=60)).isoformat()

    summary = api_body(
        await client.get(
            f"{CHECKS}/{check_id}/summary", params={"since": since}, headers=viewer
        )
    )
    history = api_body(
        await client.get(
            f"{CHECKS}/{check_id}/history", params={"since": since}, headers=viewer
        )
    )

    assert summary["total"] == 3
    assert datetime.fromisoformat(summary["since"]) == datetime.fromisoformat(since)
    assert (history["bucket_seconds"], len(history["points"])) == (60, 3)
    assert datetime.fromisoformat(history["since"]) == datetime.fromisoformat(since)


@pytest.mark.parametrize("route", ["history", "summary"])
@pytest.mark.parametrize(
    "days_ago", [-1, 31], ids=["in the future", "past thirty days"]
)
async def test_a_since_outside_the_window_is_refused(
    db: AsyncSession, client: AsyncClient, route: str, days_ago: int
) -> None:
    viewer = await _as(db, "viewer")
    now = utc_now()
    check_id = await _check_with_results(db, [2], now)

    resp = await client.get(
        f"{CHECKS}/{check_id}/{route}",
        params={"since": (now - timedelta(days=days_ago)).isoformat()},
        headers=viewer,
    )

    assert resp.status_code == 422, resp.text
    assert "since" in resp.text


@pytest.mark.parametrize("max_points", [2, 3, 10, 24, 97, 500])
@pytest.mark.parametrize("hours", [1, 24, 168, 720])
async def test_a_history_holds_at_most_max_points(
    db: AsyncSession, client: AsyncClient, hours: int, max_points: int
) -> None:
    """Results across the whole window, one stamped ahead within the clock tolerance:
    the buckets widen until they fit, and still hold the newest and the oldest."""
    viewer = await _as(db, "viewer")
    now = utc_now()
    step = max(1, hours * 60 // 400)
    ages: list[float] = [-4, *range(0, hours * 60, step), hours * 60 - 0.5]
    check_id = await _check_with_results(db, ages, now)

    body = api_body(
        await client.get(
            f"{CHECKS}/{check_id}/history",
            params={"hours": hours, "max_points": max_points},
            headers=viewer,
        )
    )

    points = [datetime.fromisoformat(p["bucket_time"]) for p in body["points"]]
    width = timedelta(seconds=body["bucket_seconds"])
    assert 0 < len(points) <= max_points
    assert points[-1] <= now + timedelta(minutes=4) < points[-1] + width
    assert points[0] <= now - timedelta(minutes=hours * 60 - 0.5) < points[0] + width


async def test_max_points_never_narrows_the_buckets(
    db: AsyncSession, client: AsyncClient
) -> None:
    viewer = await _as(db, "viewer")
    check_id = await _check_with_results(db, [1, 30], utc_now())
    path = f"{CHECKS}/{check_id}/history"

    usual = api_body(await client.get(path, headers=viewer))
    capped = api_body(
        await client.get(path, params={"max_points": 500}, headers=viewer)
    )

    assert usual["bucket_seconds"] == capped["bucket_seconds"] == 300


@pytest.mark.parametrize(("role", "listed"), [("editor", 1), ("viewer", 0)])
async def test_a_synthetic_results_artifacts_are_an_editors(
    db: AsyncSession, client: AsyncClient, role: str, listed: int
) -> None:
    """A screenshot's name is the script's to choose, as its error is."""
    headers = await _as(db, role)
    agent, check = await setup_agent_with_check(db, check_type="synthetic")
    result = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        metrics=json.dumps({"synthetic": {"steps": []}}),
    )
    db.add(result)
    await db.flush()
    db.add(
        CheckArtifact(
            check_id=check.id,
            check_result_id=result.id,
            check_result_timestamp=result.timestamp,
            artifact_type=CheckArtifactType.SCREENSHOT,
            content_type=ArtifactContentType.PNG,
            filename="shot.png",
            size_bytes=4,
            data=b"\x89PNG",
        )
    )
    await db.flush()

    body = api_body(
        await client.get(f"{CHECKS}/{check.id}/results/{result.id}", headers=headers)
    )

    assert len(body["artifacts"]) == listed
