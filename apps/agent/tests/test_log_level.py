"""The agent logs at the first level its environment names that can be read."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

pytestmark = pytest.mark.unit

_SAYS = "import logging, app.main; print(logging.getLogger().level)"


@pytest.mark.parametrize(
    ("given", "level"),
    [
        ({}, 20),
        ({"LOG__LEVEL": "", "LOG_LEVEL": ""}, 20),
        ({"LOG_LEVEL": "DEBUG"}, 10),
        ({"LOG__LEVEL": "", "LOG_LEVEL": "DEBUG"}, 10),
        ({"LOG__LEVEL": "VERBOSE", "LOG_LEVEL": "DEBUG"}, 10),
        ({"LOG__LEVEL": "warning", "LOG_LEVEL": "DEBUG"}, 30),
        ({"LOG__LEVEL": "\N{SUPERSCRIPT TWO}"}, 20),
    ],
    ids=["none", "empty", "second", "first empty", "misspelt", "both", "no number"],
)
async def test_the_level_is_the_first_that_can_be_read(
    given: dict[str, str], level: int
) -> None:
    kept = {k: v for k, v in os.environ.items() if k not in ("LOG__LEVEL", "LOG_LEVEL")}
    agent = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _SAYS,
        env=kept | given,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    said, failed = await agent.communicate()

    assert agent.returncode == 0, failed.decode()[-600:]
    assert int(said.splitlines()[-1]) == level
