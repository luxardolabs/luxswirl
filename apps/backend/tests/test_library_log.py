"""A line the MCP library writes says where in it and what kind of error, never what a
caller sent; every other line is as it was made."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FunctionType

import mcp
import pytest
from app.core.library_log import KEPT_LINES, hold_library_lines
from app.core.logging_config import configure_logging
from app.core.logging_options import logging_options
from app.shared.logger import THIRD_PARTY_LEVELS

SECRET = "Plantedvalue4815"
LIBRARY = Path(mcp.__file__).parent


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def records() -> Iterator[list[logging.LogRecord]]:
    handler = _Records()
    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    hold_library_lines()
    try:
        yield handler.records
    finally:
        root.removeHandler(handler)
        root.setLevel(before)


def _as_in[T](file: Path, function: Callable[..., T]) -> Callable[..., T]:
    """`function` as if it stood at the top of `file`."""
    code = function.__code__.replace(co_filename=str(file), co_firstlineno=1)
    moved: Callable[..., T] = FunctionType(
        code, function.__globals__, None, None, function.__closure__
    )
    return moved


def _raises() -> None:
    raise ValueError(SECRET)


def _said(record: logging.LogRecord) -> str:
    return logging.Formatter().format(record)


# Each way the library writes of an error: its text in the line, or its traceback.
WRITES: dict[str, Callable[[Exception], None]] = {
    "root, text": lambda e: logging.getLogger().warning(str(e)),
    "root, traceback": lambda e: logging.getLogger().error("Failed: %s", e, exc_info=e),
    "a later logger": lambda e: logging.getLogger("made.later").error(
        "Failed: %s", e, exc_info=e
    ),
    "a later logger of its own": lambda e: logging.getLogger("mcp.made.later").debug(
        "Failed: %s", SECRET, exc_info=e
    ),
    "the error alone": lambda e: logging.getLogger("mcp.made.later").error(e),
    "words it is kept for": lambda e: logging.getLogger().error(
        "Response sent", exc_info=e
    ),
}


def _write_of_an_error(file: Path, write: Callable[[Exception], None]) -> None:
    try:
        _as_in(file, _raises)()
    except ValueError as error:
        _as_in(file, write)(error)


@pytest.mark.parametrize("way", WRITES)
def test_a_library_line_says_where_and_what_kind(
    records: list[logging.LogRecord], way: str
) -> None:
    _write_of_an_error(LIBRARY / "shared" / "later.py", WRITES[way])

    [record] = records
    assert re.fullmatch(
        r"MCP library: mcp/shared/later\.py line \d, "
        r"ValueError raised at later\.py line 2",
        _said(record),
    )
    assert SECRET not in str(vars(record))


def _write_group() -> None:
    logging.getLogger().warning(SECRET)


def test_a_group_s_errors_are_named(records: list[logging.LogRecord]) -> None:
    try:
        raise ExceptionGroup(SECRET, [KeyError(SECRET), OSError(SECRET)])
    except ExceptionGroup:
        _as_in(LIBRARY / "later.py", _write_group)()

    assert "ExceptionGroup of KeyError, OSError raised at" in _said(records[0])


def test_a_line_through_a_library_logger_is_held_wherever_it_is_written(
    records: list[logging.LogRecord],
) -> None:
    logging.getLogger("mcp.server").info("sent %s", SECRET)

    assert SECRET not in _said(records[0])


@pytest.mark.parametrize(
    "file",
    [
        Path("/app/app/mcp/server.py"),
        LIBRARY.with_name("mcp_other") / "session.py",
        LIBRARY.with_name("starlette") / "mcp" / "session.py",
    ],
)
def test_any_other_line_is_as_it_was_made(
    records: list[logging.LogRecord], file: Path
) -> None:
    _write_of_an_error(file, WRITES["root, traceback"])

    [record] = records
    assert record.getMessage() == f"Failed: {SECRET}"
    assert record.exc_info


def test_the_kept_lines_are_the_library_s_own_words() -> None:
    """A line it no longer writes is no longer kept."""
    source = "".join(path.read_text() for path in LIBRARY.rglob("*.py"))
    gone = [line for line in KEPT_LINES if line.removesuffix("None") not in source]
    assert gone == []


@pytest.mark.parametrize("words", ["Response sent", "Got it"])
def test_what_a_library_line_carries_beside_its_words_is_dropped(
    records: list[logging.LogRecord], words: str
) -> None:
    def write() -> None:
        logging.getLogger().error(words, extra={"uri": SECRET}, stack_info=True)

    _as_in(LIBRARY / "later.py", write)()

    [record] = records
    assert SECRET not in str(vars(record))
    assert record.stack_info is None


def test_the_trace_a_library_line_belongs_to_is_kept(
    records: list[logging.LogRecord],
) -> None:
    ids = {"otelTraceID": "a" * 32, "otelSpanID": "b" * 16}

    logging.getLogger("mcp.server").error("Got %s", SECRET, extra=ids)

    [record] = records
    assert vars(record)["otelTraceID"] == ids["otelTraceID"]
    assert vars(record)["otelSpanID"] == ids["otelSpanID"]


def test_another_line_keeps_its_fields(records: list[logging.LogRecord]) -> None:
    logging.getLogger("luxswirl.mcp.server").error("Got it", extra={"tool": SECRET})

    assert vars(records[0])["tool"] == SECRET


def test_the_server_s_own_handler_is_held_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The handler `configure_logging()` makes, as app/main.py sets it up: the line that
    reaches stdout holds nothing of what was sent."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    before = root.level
    levels = {name: logging.getLogger(name).level for name in THIRD_PARTY_LEVELS}
    try:
        configure_logging(**logging_options())
        hold_library_lines()
        hold_library_lines()
        [handler] = root.handlers
        assert len(handler.filters) == 1
        _write_of_an_error(LIBRARY / "later.py", WRITES["root, traceback"])
        _write_of_an_error(LIBRARY / "later.py", WRITES["a later logger"])
    finally:
        root.setLevel(before)
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)

    written = capsys.readouterr().out.splitlines()
    assert len(written) == 2
    assert all("MCP library: mcp/later.py" in line for line in written)
    assert SECRET not in "".join(written)
