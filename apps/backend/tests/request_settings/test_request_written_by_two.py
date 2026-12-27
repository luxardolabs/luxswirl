"""Two people writing one check's request at once: neither leaves what was refused."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from app.core.config import settings
from app.core.rate_limit import limiter
from app.models.check_model import Check
from fixtures.envelope import api_body
from request_settings.test_request_settings import URL, _create
from stored_secrets.scene import CHECKS, caller, holder, make_secret

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def test_two_writes_of_one_check(worker_db: Any) -> None:
    async with worker_db() as s:
        admin, agent = await caller(s), await holder(s)
        await s.commit()
        assert (
            await make_secret(admin, agent, origins=["https://api.example.test"])
        ).status_code == 201
        ids = []
        for n in range(16):
            made = await _create(admin, agent, display_name=f"c{n}", http_method="POST")
            assert made.status_code == 201, made.text
            ids.append(api_body(made)["id"])
        await s.commit()
    seen = []
    for n, one in enumerate(ids):
        pair = (
            ({"headers": {"X-T": "{{secret:db}}"}}, {"target": "https://192.0.2.9/"})
            if n % 2
            else ({"body": "x"}, {"http_method": "GET"})
        )
        first, second = pair if n % 4 < 2 else pair[::-1]
        done = await asyncio.gather(
            *(admin.patch(f"{CHECKS}/{one}", json=each) for each in (first, second))
        )
        codes = sorted(d.status_code for d in done)
        async with worker_db() as s:
            check = await s.get(Check, UUID(one))
        seen.append(codes)
        assert 500 not in codes, [d.text for d in done]
        assert not (check.headers and check.target != URL), codes
        assert not (check.body and check.http_method == "GET"), codes
    assert any(codes[0] == 200 for codes in seen), seen
