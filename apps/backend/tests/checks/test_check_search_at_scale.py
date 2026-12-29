"""A search over many checks: each target is decrypted and matched in a worker thread,
never on the event loop, and any number of matches is one statement's parameter.

Judged by thread, not by elapsed time, so the verdict does not move with the machine's
load."""

from __future__ import annotations

import threading
from typing import Any

import pytest
from app.core import encrypted_types
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from cryptography.fernet import Fernet
from fixtures.factories import make_agent, make_check
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


class _Watched:
    """The cipher, noting the thread of each value it decrypts."""

    def __init__(self, cipher: Fernet, threads: list[int]) -> None:
        self._cipher = cipher
        self._threads = threads

    def decrypt(self, value: bytes) -> bytes:
        self._threads.append(threading.get_ident())
        return self._cipher.decrypt(value)

    def encrypt(self, value: bytes) -> bytes:
        return self._cipher.encrypt(value)


@pytest.fixture
def decrypted_on(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    threads: list[int] = []
    cipher = _Watched(encrypted_types._configured_fernet(), threads)
    monkeypatch.setattr(encrypted_types, "_configured_fernet", lambda: cipher)
    return threads


async def _checks(db: AsyncSession, *targets: str) -> None:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    db.add_all(
        make_check(agent_id=agent.id, check_type="http", target=target)
        for target in targets
    )
    await db.flush()


@pytest.mark.parametrize("searched", ["list", "dashboard", "page"])
async def test_a_search_decrypts_off_the_event_loop(
    db: AsyncSession, decrypted_on: list[int], searched: str
) -> None:
    await _checks(db, "https://one.example.test", "https://two.example.test")
    # Found by none, so no check is loaded, and none decrypted, for the page itself.
    nothing: Any = "no-such-check"

    if searched == "list":
        _, total = await CheckCRUD.list_paginated(db, search=nothing)
    elif searched == "dashboard":
        _, total = await CheckResultCRUD.get_checks_with_agents_filtered(
            db, search=nothing
        )
    else:
        known = await CheckResultCRUD.get_search_text(db)
        assert sorted(target for _, target in known.values()) == [
            "https://one.example.test",
            "https://two.example.test",
        ]
        _, total = await CheckResultCRUD.get_checks_with_agents_filtered(
            db, search=nothing, searched=known
        )

    assert total == 0
    assert len(decrypted_on) == 2
    assert threading.get_ident() not in decrypted_on


async def test_more_matches_than_a_statement_takes_parameters(
    db: AsyncSession,
) -> None:
    """PostgreSQL's protocol takes 32,767 parameters a statement."""
    many = 33_000
    agent = make_agent()
    db.add(agent)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO checks (id, agent_id, display_name, check_type, target,"
            " enabled, assignment_mode, retry_interval_seconds)"
            " SELECT gen_random_uuid(), :agent, 'bulk ' || n, 'http',"
            " 'https://' || n || '.example.test', true, 'manual', 30"
            " FROM generate_series(1, :many) AS n"
        ),
        {"agent": agent.id, "many": many},
    )

    listed, in_list = await CheckCRUD.list_paginated(db, search="BULK", limit=5)
    drawn, on_dashboard = await CheckResultCRUD.get_checks_with_agents_filtered(
        db, search="example.test", limit=5
    )

    assert (len(listed), in_list) == (5, many)
    assert (len(drawn), on_dashboard) == (5, many)
