"""The server's log levels are set by the names its docs give, and no value stops it."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from app.core.config import LoggingSettings
from fixtures.server_process import HOST, ROOT, said, server_process

DEFAULT_MODULES = {
    "luxswirl.services.check": "ERROR",
    "luxswirl.services.check_result": "ERROR",
}
NAMES = ("LOG__LEVEL", "LOG_LEVEL", "LOG__MODULE_LEVELS", "LOG_MODULE_LEVELS")


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize(
    ("given", "level"),
    [
        ({}, "INFO"),
        ({"LOG_LEVEL": "DEBUG"}, "DEBUG"),
        ({"LOG__LEVEL": "DEBUG"}, "DEBUG"),
        ({"LOG__LEVEL": "WARNING", "LOG_LEVEL": "DEBUG"}, "WARNING"),
        ({"LOG__LEVEL": "", "LOG_LEVEL": "DEBUG"}, "DEBUG"),
        ({"LOG__LEVEL": "", "LOG_LEVEL": ""}, "INFO"),
        ({"LOG__LEVEL": " debug "}, "DEBUG"),
        ({"LOG_LEVEL": "warn"}, "WARN"),
        ({"LOG__LEVEL": "10"}, "10"),
        ({"LOG__LEVEL": "VERBOSE"}, "INFO"),
        ({"LOG__LEVEL": "VERBOSE", "LOG_LEVEL": "DEBUG"}, "DEBUG"),
        ({"LOG__LEVEL": '"INFO"', "LOG_LEVEL": "DEBUG"}, "DEBUG"),
        ({"LOG__LEVEL": "  ", "LOG_LEVEL": "DEBUG"}, "DEBUG"),
        ({"LOG__LEVEL": "VERBOSE", "LOG_LEVEL": "LOUD"}, "INFO"),
        ({"LOG_LEVEL": "VERBOSE"}, "INFO"),
        ({"LOG__LEVEL": "\N{SUPERSCRIPT TWO}"}, "INFO"),
        ({"LOG__LEVEL": "9" * 5000}, "INFO"),
        ({"LOG__LEVEL": '{"a": 1}'}, "INFO"),
    ],
)
def test_the_level_is_the_first_name_given(
    environment: pytest.MonkeyPatch, given: dict[str, str], level: str
) -> None:
    for name, value in given.items():
        environment.setenv(name, value)

    assert LoggingSettings().level == level


@pytest.mark.parametrize(
    ("value", "levels"),
    [
        ('{"a": "debug", "b": 10}', {"a": "DEBUG", "b": "10"}),
        ('{"a": "VERBOSE", "b": true, "c": null, "d": "ERROR"}', {"d": "ERROR"}),
        ("{}", {}),
        ("", DEFAULT_MODULES),
        ("a=DEBUG", DEFAULT_MODULES),
        ("[1]", DEFAULT_MODULES),
        ("[" * 100_000, DEFAULT_MODULES),
        ('{"a": ' + "9" * 5000 + "}", DEFAULT_MODULES),
    ],
    ids=["good", "mixed", "none", "empty", "no json", "a list", "deep", "long number"],
)
def test_a_module_level_that_cannot_be_read_is_left_out(
    environment: pytest.MonkeyPatch, value: str, levels: dict[str, str]
) -> None:
    environment.setenv("LOG__MODULE_LEVELS", value)

    assert LoggingSettings().module_levels == levels


CHECK, RESULT, ACCESS_LOG = LOGGERS = (
    "luxswirl.services.check",
    "luxswirl.services.check_result",
    "uvicorn.access",
)
# Logging set up as the server's entry point does, in a process of its own.
LEVELS_SET = f"""
import json, logging
from app.core.logging_config import configure_logging
from app.core.logging_options import logging_options
configure_logging(**logging_options())
print(json.dumps([
    logging.getLevelName(logging.getLogger(name).getEffectiveLevel())
    for name in {LOGGERS!r}
]))
"""


@pytest.mark.parametrize(
    ("given", "levels"),
    [
        ({}, ["ERROR", "ERROR", "WARNING"]),
        (
            {"LOG_MODULE_LEVELS": {ACCESS_LOG: "INFO"}},
            ["ERROR", "ERROR", "INFO"],
        ),
        ({"LOG_MODULE_LEVELS": {CHECK: "DEBUG"}}, ["DEBUG", "ERROR", "WARNING"]),
        ({"LOG_MODULE_LEVELS": {}}, ["ERROR", "ERROR", "WARNING"]),
        ({"LOG_MODULE_LEVELS": "a=DEBUG"}, ["ERROR", "ERROR", "WARNING"]),
        ({"LOG_MODULE_LEVELS": {CHECK: "OFF"}}, ["INFO", "ERROR", "WARNING"]),
        ({"LOG__MODULE_LEVELS": {ACCESS_LOG: "INFO"}}, ["INFO", "INFO", "INFO"]),
        (
            {
                "LOG__MODULE_LEVELS": {CHECK: "WARNING", ACCESS_LOG: "INFO"},
                "LOG_MODULE_LEVELS": {CHECK: "DEBUG"},
            },
            ["DEBUG", "INFO", "INFO"],
        ),
        (
            {
                "LOG__MODULE_LEVELS": "a=DEBUG",
                "LOG_MODULE_LEVELS": {ACCESS_LOG: "INFO"},
            },
            ["ERROR", "ERROR", "INFO"],
        ),
    ],
    ids=[
        "neither",
        "last alone",
        "last alone, over a default",
        "last alone, none",
        "last alone, unreadable",
        "last alone, no level",
        "first alone, in place of the defaults",
        "both",
        "first unreadable",
    ],
)
async def test_the_loggers_have_the_levels_the_two_names_give(
    given: dict[str, str | dict[str, str]], levels: list[str]
) -> None:
    env = {name: value for name, value in os.environ.items() if name not in NAMES}
    env |= {
        name: value if isinstance(value, str) else json.dumps(value)
        for name, value in given.items()
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        LEVELS_SET,
        cwd=ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
    )
    out, _ = await process.communicate()

    assert process.returncode == 0
    assert json.loads(out.splitlines()[-1]) == levels


async def _seen(log: Path, **given: str) -> set[str]:
    """The levels of the lines a server started with `given` writes, and "access log"
    when it writes one for a request."""
    async with server_process(log, **given) as (_, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"GET /health?asked=1 HTTP/1.1\r\nHost: {HOST}\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        assert b" 200 " in await reader.read()
        writer.close()
        await asyncio.sleep(0.3)
    lines = [json.loads(x) for x in said(log).splitlines() if x.startswith("{")]
    seen = {str(line["level"]) for line in lines}
    if any("/health?asked=1" in line["message"] for line in lines):
        seen.add("access log")
    return seen


ACCESS = '{"uvicorn.access": "INFO"}'
NO_ACCESS = '{"uvicorn.access": "ERROR"}'


@pytest.mark.integration
@pytest.mark.parametrize(
    ("given", "has", "has_not"),
    [
        ({}, {"INFO"}, {"DEBUG", "access log"}),
        ({"LOG_LEVEL": "DEBUG"}, {"DEBUG"}, {"access log"}),
        ({"LOG__LEVEL": "DEBUG"}, {"DEBUG"}, {"access log"}),
        ({"LOG__LEVEL": "ERROR", "LOG_LEVEL": "DEBUG"}, set(), {"INFO", "DEBUG"}),
        ({"LOG_MODULE_LEVELS": ACCESS}, {"access log"}, {"DEBUG"}),
        ({"LOG__MODULE_LEVELS": ACCESS}, {"access log"}, {"DEBUG"}),
        (
            {"LOG__MODULE_LEVELS": ACCESS, "LOG_MODULE_LEVELS": NO_ACCESS},
            {"INFO"},
            {"access log"},
        ),
        (
            {"LOG__MODULE_LEVELS": NO_ACCESS, "LOG_MODULE_LEVELS": ACCESS},
            {"access log"},
            {"DEBUG"},
        ),
        (
            {
                "LOG__LEVEL": "VERBOSE",
                "LOG_LEVEL": "",
                "LOG__MODULE_LEVELS": "a=DEBUG",
                "LOG_MODULE_LEVELS": "",
            },
            {"INFO"},
            {"DEBUG", "access log"},
        ),
    ],
    ids=[
        "neither",
        "level",
        "level, documented",
        "both levels",
        "modules",
        "modules, documented",
        "both modules, off last",
        "both modules, on last",
        "none can be read",
    ],
)
async def test_the_server_logs_at_the_level_its_settings_name(
    real_commits: None,
    tmp_path: Path,
    given: dict[str, str],
    has: set[str],
    has_not: set[str],
) -> None:
    seen = await _seen(tmp_path / "log", **given)

    assert has <= seen
    assert not has_not & seen
