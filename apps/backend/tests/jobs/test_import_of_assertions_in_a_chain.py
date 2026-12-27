"""An import that overwrites checks of one chain, moving links and assertions in one
file: each entry's assertions are its own, whatever becomes of its link, and one whose
assertions its type cannot judge changes nothing of its check."""

from __future__ import annotations

from typing import Any

import pytest
from app.models.agent_model import Agent
from app.shared.agent_protocol import AGENT_FEATURES
from jobs.test_import_parent_links_attacks import _agent, _checks, _import_raw, _row

pytestmark = pytest.mark.integration

PAGE = [{"on": "body", "op": "contains", "value": "Welcome"}]
QUERY = [{"query": "status", "op": "eq", "value": "ok"}]


def _entry(name: str, check_type: str = "http", **settings: Any) -> dict[str, Any]:
    target = "http://192.0.2.10/"
    return {"name": name, "check_type": check_type, "target": target, **settings}


async def test_links_and_assertions_are_replaced_together(worker_db) -> None:
    agent_id = await _agent(worker_db)
    async with worker_db() as s:
        agent = await s.get(Agent, agent_id)
        assert agent is not None
        agent.features = list(AGENT_FEATURES)
        await s.commit()
    made = [
        _entry("service", assertions=PAGE, depends_on="vm"),
        _entry("vm", assertions=PAGE, keep_failed_answer=True, depends_on="switch"),
        _entry("switch", assertions=PAGE),
        _entry("api", "json", assertions=QUERY, depends_on="switch"),
    ]
    first = await _import_raw(worker_db, agent_id, made, "merge")
    assert (await _row(worker_db, first)).progress["created"] == 4

    changed = [
        # The chain turned over, and the assertions of its ends moved with it.
        _entry("service", assertions=None, depends_on=None),
        _entry("switch", depends_on="vm"),
        _entry("vm", "json", assertions=QUERY, depends_on="service"),
        # A page's assertion on a json check: refused whole, its link too.
        _entry("api", "json", assertions=PAGE, depends_on="service"),
    ]
    second = await _import_raw(worker_db, agent_id, changed, "replace")

    progress = (await _row(worker_db, second)).progress
    assert (progress["updated"], progress["failure_count"]) == (3, 1), progress
    assert progress["parent_not_linked_count"] == 0
    (error,) = progress["errors"]
    assert error.startswith("api: "), error
    checks = await _checks(worker_db, agent_id)
    ids = {check.id: name for name, check in checks.items()}
    assert {
        name: (check.assertions, ids.get(check.depends_on_check_id))
        for name, check in checks.items()
    } == {
        "service": (None, None),
        "vm": (QUERY, "service"),
        "switch": (PAGE, "vm"),
        "api": (QUERY, "switch"),
    }
    assert checks["vm"].keep_failed_answer is True
