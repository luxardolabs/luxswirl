"""The agent raises its open-files limit at start, up to its hard one."""

from __future__ import annotations

import resource

import pytest
from app import main

pytestmark = pytest.mark.unit

NO_LIMIT = resource.RLIM_INFINITY


@pytest.mark.parametrize(
    ("soft", "hard", "after"),
    [
        (1024, 524288, main.OPEN_FILES),
        (1024, 4096, 4096),
        (1024, NO_LIMIT, main.OPEN_FILES),
        (100_000, 524288, 100_000),
        (NO_LIMIT, NO_LIMIT, NO_LIMIT),
    ],
)
def test_the_limit_is_raised_and_never_lowered(
    soft, hard, after, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [(soft, hard)]
    monkeypatch.setattr(main.resource, "getrlimit", lambda _: now[0])
    monkeypatch.setattr(
        main.resource, "setrlimit", lambda _, limits: now.__setitem__(0, limits)
    )

    assert main._raise_open_files_limit() == after
    assert now[0] == (after, hard)
