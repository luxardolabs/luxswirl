"""An import with overwrite where an entry in the middle fails: the check it names
is untouched and its neighbours are saved whole."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.check_model import Check
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from fixtures.factories import make_agent, make_check
from sqlalchemy import select

pytestmark = pytest.mark.integration

BAD: dict[str, dict[str, Any]] = {
    "control": {
        "check_type": "http",
        "target": "http://192.0.2.10/",
        "http_method": "PUT",
    },
    "refused by its schema": {"check_type": "nope", "target": "x"},
    "tcp with no port": {"check_type": "tcp", "target": "192.0.2.10"},
    "blocked address": {"check_type": "http", "target": "http://169.254.169.254/"},
    "script refused": {
        "check_type": "synthetic",
        "target": "https://192.0.2.10/",
        "script_code": "import os\nasync def run_check(page):\n    return os.environ\n",
    },
}


@pytest.mark.parametrize("bad", BAD)
async def test_the_entries_around_a_failed_one_are_whole(worker_db, bad: str) -> None:
    async with worker_db() as s:
        agent = make_agent()
        s.add(agent)
        await s.flush()
        for name in ("a", "router", "web"):
            s.add(
                make_check(
                    agent_id=agent.id,
                    display_name=name,
                    check_type="http",
                    target="http://192.0.2.10/old",
                    check_config={"http_method": "GET", "expected_status": 204},
                )
            )
        await s.commit()
        agent_id = agent.id
    good = {
        "check_type": "http",
        "target": "http://192.0.2.10/new",
        "http_method": "POST",
    }
    entries = [
        {"name": "a", **good},
        {"name": "router", **BAD[bad]},
        {"name": "web", **good, "depends_on": "router"},
        {"name": "made", **good, "depends_on": "router"},
    ]
    async with worker_db() as s:
        outcome = await CheckTransferCoreService.bulk_import_checks(
            s, agent_id, entries, overwrite=True, actor_is_admin=True
        )
        await s.commit()
    async with worker_db() as s:
        found = {
            c.display_name: c
            for c in (await s.scalars(select(Check).where(Check.agent_id == agent_id)))
        }
        router = found["router"]
        for name in ("a", "web", "made"):
            assert found[name].target.endswith("/new"), outcome
            assert found[name].check_config["http_method"] == "POST"
        if bad != "control":
            assert router.target == "http://192.0.2.10/old"
            assert router.check_type == "http"
            assert router.check_config == {"http_method": "GET", "expected_status": 204}
            assert router.script_code is None
            assert [e["check"] for e in outcome["errors"]] == ["router"], outcome
        assert found["web"].depends_on_check_id == router.id, outcome
        assert found["made"].depends_on_check_id == router.id, outcome
