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
from app.core import library_log
from app.core.library_log import KEPT_LINES, hold_library_lines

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
    hold_library_lines()
    handler = _Records()
    root = logging.getLogger()
    before = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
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


def test_no_part_of_the_library_we_run_adds_fields_to_a_line() -> None:
    """A record's added fields come after it is made, so they are not held."""
    ours = [LIBRARY / "shared", LIBRARY / "server" / "lowlevel"]
    files = [f for folder in ours for f in folder.rglob("*.py")]
    files += LIBRARY.glob("server/*.py")
    assert files
    assert [f.name for f in files if "extra={" in f.read_text()] == []


def test_it_is_set_up_once() -> None:
    hold_library_lines()
    first: Callable[..., logging.LogRecord] = logging.getLogRecordFactory()
    hold_library_lines()
    assert logging.getLogRecordFactory() is first
    assert first is library_log.library_record
