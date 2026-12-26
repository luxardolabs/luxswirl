"""What a check asks of an answer: a JSONata query compared with the expected value,
or what it asserts of a page's text or of what several queries find.

A query, or a pattern with a repeat in it, can take minutes over a few kilobytes, and
nothing stops Python in the middle of one: not a cancelled task, nor a query's own
timeout, which looks only between two steps. So a question is answered in the agent
itself (`quick_verdict`) only when it is bounded by its shape: a query of steps that
each read the answer once, a pattern with little to repeat over. Every other one is
answered by a process that can be killed (`_answer_process`), whose program is `main`
here. This module imports nothing of the agent but what judges an answer: that process
starts in a few hundredths of a second and holds nothing it does not need.
"""

import json
import math
import re
import resource
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

import jsonata
from jsonata.utils import Utils

from app.checks._assertions import (
    BAD_PATTERN,
    QUICK_SEARCH_COST,
    UnreadablePatternError,
    failure,
    page_failures,
    quick_on_page,
    search_cost,
    shortened,
)
from app.checks._charset import answer_text
from app.checks._json_assertions import NOTHING, named, value_failure

# The most of an answer, and of a query's text, that is read in the agent itself.
_QUICK_BYTES = 64 * 1024
_QUICK_PATH_CHARS = 500
# The most a query costs there: the answer's bytes times the query's parts, each
# part reading the answer at most once.
_QUICK_QUERY_COST = 200_000
# The binary operators and functions that read what they are given once.
_READS_ONCE = frozenset(
    {"=", "!=", "<", "<=", ">", ">=", "and", "or", "+", "-", "*", "%", "&"}
)
_READS_ONCE_FUNCTIONS = frozenset(
    {"abs", "average", "boolean", "count", "exists", "length", "lowercase", "max"}
    | {"min", "not", "number", "string", "sum", "uppercase"}
)

# The most of an error kept: far past what a result's error is cut to, so a value of
# many megabytes never travels whole.
_MAX_ERROR_CHARS = 8192

# How long past its time a question may run before its process ends itself: the
# agent kills it sooner, so this is for a process whose agent is gone.
_ALARM_GRACE_SECONDS = 5.0

# The most memory a process holds once it answered and is still given another question:
# Python keeps much of what a large answer took.
_MOST_HELD_BYTES = 64 << 20

type Failure = Literal[
    "invalid_response",
    "content_mismatch",
    "invalid_config",
    "timeout_error",
    "unknown_error",
]


@dataclass(frozen=True)
class JsonQuestion:
    """Whether what `path` finds in a JSON answer compares with `expected`, when there
    is a `path`, and what each of `assertions` finds is as it says."""

    path: str | None
    expected: Any
    comparison: str
    # What is left of the run's time: the queries together end themselves past it.
    seconds: float
    assertions: list[dict[str, Any]] = field(default_factory=list)

    def queries(self) -> list[str]:
        """Every query it asks, in order."""
        asked = [] if self.path is None else [self.path]
        return [*asked, *(each["query"] for each in self.assertions)]

    def patterns(self) -> list[str]:
        """Every pattern it searches for."""
        compared = self.comparison == "regex" and isinstance(self.expected, str)
        asked = [self.expected] if compared else []
        matched = (each["value"] for each in self.assertions if each["op"] == "matches")
        return [*asked, *matched]


@dataclass(frozen=True)
class PageQuestion:
    """Whether an answer's text holds each of `assertions` (`_assertions`). It is read
    by `charset`, the one its headers name, or by its own when they name none."""

    assertions: list[dict[str, Any]]
    charset: str | None
    seconds: float


type Question = JsonQuestion | PageQuestion


@dataclass(frozen=True)
class Verdict:
    """The answer to a question: `failure` names the kind of a failed one (a
    `CheckFailureKind` value)."""

    success: bool
    error: str | None = None
    failure: Failure | None = None


PASSED = Verdict(True)

# jsonata's code for a query that ran past its time.
_QUERY_TIMED_OUT = "D1012"


class JSONPathError(Exception):
    """Exception for JSON path resolution errors."""


def _failed(error: str, kind: Failure | None) -> Verdict:
    return Verdict(False, error[:_MAX_ERROR_CHARS], kind)


def _query_parts(node: Any) -> float:
    """How many parts of a parsed query read the answer; infinite for a query with a
    part that may read it many times over, run for long on its own, or is not known."""
    if any(
        getattr(node, name, None)
        for name in ("ancestor", "focus", "group", "index", "tuple")
    ):
        return math.inf
    parts = 1.0
    match node.type:
        case "name" | "number" | "string" | "value" | "wildcard":
            pass
        case "variable" if node.value == "":
            pass
        case "path":
            parts += sum(_query_parts(step) for step in node.steps)
        case "binary" if node.value in _READS_ONCE:
            parts += _query_parts(node.lhs) + _query_parts(node.rhs)
        case "function" if (
            node.procedure.type == "variable"
            and node.procedure.value in _READS_ONCE_FUNCTIONS
        ):
            parts += sum(_query_parts(each) for each in node.arguments)
        case _:
            return math.inf
    for stage in [
        *(getattr(node, "stages", None) or []),
        *(getattr(node, "predicate", None) or []),
    ]:
        if stage.type != "filter":
            return math.inf
        parts += _query_parts(stage.expr)
    return parts


def _query_cost(size: int, path: str) -> float:
    """What the query `path` of an answer of `size` bytes costs; infinite for one with
    no bound."""
    if not path:
        return 0
    if "/" in path:
        # It may hold a regular expression, which reading the query compiles.
        return math.inf
    try:
        parts = _query_parts(jsonata.Jsonata(path).ast)
    # swallowed-exceptions: a query that does not parse is refused at once, by name,
    # wherever it is run.
    except Exception:
        return 0
    return size * parts


def _quick_text_chars(size: int, question: JsonQuestion) -> int | None:
    """The longest text a query may find for the question to stay bounded, of an answer
    of `size` bytes; None when it is not bounded already."""
    queries = question.queries()
    if size > _QUICK_BYTES or sum(map(len, queries)) > _QUICK_PATH_CHARS:
        return None
    cost = sum(_query_cost(size, each) for each in queries)
    if cost > _QUICK_QUERY_COST:
        return None
    # A query finds no longer text than it reads, unless it writes one itself.
    longest = max(size, int(cost))
    searched = sum(search_cost(each, longest) for each in question.patterns())
    return longest if searched <= QUICK_SEARCH_COST else None


def _resolve_json_path(
    json_data: Any, path: str, seconds: float, longest: int | None
) -> Any:
    """Resolve a JSONata query expression to a value.

    Uses JSONata (jsonata.org) query language for full Uptime Kuma compatibility.

    Supports:
    - Simple paths: data.users.name
    - Array indexing: data.users[0].name
    - Quoted keys: printers."printer.with.dots".status
    - Wildcards: printers.*.status
    - Filters: printers[status="online"]
    - Functions: $count(printers), $sum(printers.*.page_count)
    - Predicates: printers[page_count > 1000]

    See https://jsonata.org for full query syntax documentation.

    Args:
        json_data: The parsed JSON data
        path: The JSONata query expression
        seconds: What is left of the run's time
        longest: The longest text it may find in the agent itself; None for any

    Returns:
        The value(s) returned by the query

    Raises:
        JSONPathError: If the query cannot be resolved or is invalid
        TimeoutError: It ran past `seconds`
    """
    # Handle empty path - return entire document
    if not path:
        return json_data

    found = _found(json_data, path, seconds, longest)
    return None if found is NOTHING else found


class _NotQuickError(Exception):
    """The question is not bounded after all: it is for a process of its own."""


def _found(json_data: Any, path: str, seconds: float, longest: int | None) -> Any:
    """What the query `path` finds, a null as None and nothing as `NOTHING`.

    Raises:
        JSONPathError, TimeoutError: As `_resolve_json_path`.
        _NotQuickError: It finds a text longer than `longest` characters.
    """
    try:
        # Compile and evaluate the JSONata expression
        expr = jsonata.Jsonata(path, timeout=max(0, int(seconds * 1000)))
        # Converted, a null could not be told from nothing.
        expr.set_output_convert_nulls(False)
        found = expr.evaluate(json_data)
        found = NOTHING if found is None else Utils.convert_nulls(found)

    except MemoryError:
        raise
    except Exception as e:
        if isinstance(e, jsonata.JException) and e.error == _QUERY_TIMED_OUT:
            raise TimeoutError("The query ran out of time") from e
        # JSONata exceptions may contain technical details, make them user-friendly
        error_msg = str(e)

        # Check for common errors and provide helpful messages
        if "undefined" in error_msg.lower():
            raise JSONPathError(
                f"Path '{path}' not found in JSON response. "
                f"Check that the path exists and is spelled correctly."
            ) from e
        elif "syntax" in error_msg.lower():
            raise JSONPathError(
                f"Invalid JSONata syntax in path '{path}': {error_msg}. "
                f"See https://jsonata.org for syntax reference."
            ) from e
        else:
            raise JSONPathError(f"JSONata query error: {error_msg}") from e
    if found is NOTHING or found is None:
        return found
    if not isinstance(found, str | int | float | list | dict):
        raise JSONPathError("It finds a function, not a value: call it, as $count(...)")
    if longest is not None and isinstance(found, str) and len(found) > longest:
        raise _NotQuickError
    return found


def _compare_values(
    actual: Any, expected: Any, comparison_type: str
) -> tuple[bool, str | None]:
    """Compare actual and expected values using the specified comparison type.

    Args:
        actual: The actual value from the JSON response
        expected: The expected value from configuration
        comparison_type: Type of comparison to perform

    Returns:
        Tuple of (success, error_message)
    """
    # Convert expected value to appropriate type if needed
    try:
        if isinstance(actual, bool):
            # A boolean equals its own name alone: never "1", "0", "ok" or a
            # number (to Python, False == 0).
            named = {"true": True, "false": False}
            expected = named.get(str(expected).lower(), str(expected))
        elif isinstance(actual, int):
            # Handle integer values
            expected = int(expected)
        elif isinstance(actual, float):
            # Handle float values
            expected = float(expected)
    except ValueError, TypeError:
        # If conversion fails, use the original expected value
        pass

    # Perform comparison based on comparison_type
    if comparison_type == "equals":
        if actual == expected:
            return True, None
        return False, f"Value '{actual}' does not equal expected '{expected}'"

    elif comparison_type == "contains":
        # Check if actual contains expected
        if isinstance(actual, str) and isinstance(expected, str):
            if expected in actual:
                return True, None
            return False, f"Value '{actual}' does not contain '{expected}'"
        elif isinstance(actual, (list, tuple)):
            if expected in actual:
                return True, None
            return False, f"List '{actual}' does not contain '{expected}'"
        return (
            False,
            f"Cannot perform 'contains' comparison on {type(actual).__name__}",
        )

    elif comparison_type == "regex":
        # Match using regular expression
        if isinstance(actual, str) and isinstance(expected, str):
            if re.search(expected, actual):
                return True, None
            return False, f"Value '{actual}' does not match regex '{expected}'"
        return False, f"Cannot perform regex comparison on {type(actual).__name__}"

    elif comparison_type == "greater_than" or comparison_type == "gt":
        # Compare if actual > expected
        if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
            if actual > expected:
                return True, None
            return False, f"Value {actual} is not greater than {expected}"
        return (
            False,
            f"Cannot perform 'greater than' comparison on {type(actual).__name__}",
        )

    elif comparison_type == "less_than" or comparison_type == "lt":
        # Compare if actual < expected
        if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
            if actual < expected:
                return True, None
            return False, f"Value {actual} is not less than {expected}"
        return (
            False,
            f"Cannot perform 'less than' comparison on {type(actual).__name__}",
        )

    elif comparison_type == "not_equals" or comparison_type == "ne":
        # Compare if actual != expected
        if actual != expected:
            return True, None
        return False, f"Value '{actual}' equals '{expected}' when it should not"

    else:
        # Unknown comparison type
        return False, f"Unknown comparison type: {comparison_type}"


# The comparison types `_compare_values` performs; any other is the check's
# configuration at fault.
_COMPARISONS = frozenset(
    {"equals", "contains", "regex", "greater_than", "gt", "less_than", "lt"}
    | {"not_equals", "ne"}
)


def _compared(actual: Any, question: JsonQuestion) -> Verdict:
    """The verdict on the value the query found."""
    try:
        success, error = _compare_values(actual, question.expected, question.comparison)
    except MemoryError:
        raise
    except BAD_PATTERN as e:
        return _failed(str(e), "invalid_config")
    # swallowed-exceptions: the failure is the check's result, sent with its reason.
    except Exception as e:
        return _failed(str(e), "unknown_error")
    if success:
        return PASSED
    known = question.comparison in _COMPARISONS
    return _failed(error or "", "content_mismatch" if known else "invalid_config")


def _path_verdict(
    parsed: Any, question: JsonQuestion, path: str, longest: int | None
) -> Verdict:
    """The verdict on what `path` finds beside the expected value.

    Raises:
        TimeoutError: The query ran past the question's time.
    """
    try:
        actual = _resolve_json_path(parsed, path, question.seconds, longest)
    except JSONPathError as e:
        return _failed(f"JSON path error: {e}", "invalid_response")
    return _compared(actual, question)


def _asserted(
    parsed: Any,
    number: int,
    entry: dict[str, Any],
    seconds: float,
    longest: int | None,
) -> Verdict:
    """The verdict on the assertion `entry`, the `number`th of its check.

    Raises:
        TimeoutError: The query ran past `seconds`.
    """
    query = entry["query"]
    try:
        said = value_failure(number, entry, _found(parsed, query, seconds, longest))
    except JSONPathError as e:
        # The engine's words can quote a value of the answer whole.
        said = f"{named(query)} cannot be asked: {shortened(str(e))}"
        return _failed(failure(number, said), "invalid_response")
    except UnreadablePatternError as e:
        return _failed(str(e), "invalid_config")
    return _failed(failure(number, said), "content_mismatch") if said else PASSED


def _together(verdicts: list[Verdict]) -> Verdict:
    """One verdict of several: every failure's words, and the first one's kind."""
    failed = [each for each in verdicts if each.failure]
    if not failed:
        return PASSED
    return _failed("; ".join(each.error or "" for each in failed), failed[0].failure)


def _json_verdict(
    content: bytes, question: JsonQuestion, longest: int | None = None
) -> Verdict:
    """The verdict on a JSON answer.

    Raises:
        _NotQuickError: A query finds a text longer than `longest` characters.
        MemoryError: It takes more memory than its process may use.
    """
    until = time.monotonic() + question.seconds
    try:
        parsed = json.loads(content)
    except MemoryError:
        raise
    # swallowed-exceptions: the failure IS the check result, sent with its reason.
    except Exception as e:
        return _failed(f"Failed to parse response as JSON: {e}", "invalid_response")
    verdicts = []
    try:
        if question.path is not None:
            verdicts.append(_path_verdict(parsed, question, question.path, longest))
        for number, entry in enumerate(question.assertions, start=1):
            left = until - time.monotonic()
            verdicts.append(_asserted(parsed, number, entry, left, longest))
    except TimeoutError as e:
        return _failed(str(e), "timeout_error")
    return _together(verdicts)


def _page_verdict(content: bytes, question: PageQuestion) -> Verdict:
    """The verdict on an answer's text."""
    text = answer_text(content, question.charset)
    try:
        failures = page_failures(text, question.assertions)
    except UnreadablePatternError as e:
        return _failed(str(e), "invalid_config")
    return _failed("; ".join(failures), "content_mismatch") if failures else PASSED


def quick_verdict(content: bytes, question: Question) -> Verdict | None:
    """The verdict on a question bounded by its shape, or None for any other."""
    if isinstance(question, PageQuestion):
        if not quick_on_page(len(content), question.assertions):
            return None
        return _page_verdict(content, question)
    longest = _quick_text_chars(len(content), question)
    if longest is None:
        return None
    try:
        return _json_verdict(content, question, longest)
    except _NotQuickError:
        return None


def encoded_question(question: Question, size: int, max_memory: int) -> bytes:
    """The line that asks `question` of the answer of `size` bytes that follows it."""
    kind = "json" if isinstance(question, JsonQuestion) else "page"
    asked = {"kind": kind, "question": asdict(question)}
    return (
        json.dumps({**asked, "size": size, "max_memory": max_memory}).encode() + b"\n"
    )


def decoded_verdict(line: bytes) -> tuple[Verdict, bool]:
    """The verdict in the line a process answered with, and whether the process is
    fit for another question."""
    answered = json.loads(line)
    return Verdict(**answered["verdict"]), answered["fit"]


def _verdict(asked: dict[str, Any], content: bytes) -> Verdict:
    if asked["kind"] == "json":
        return _json_verdict(content, JsonQuestion(**asked["question"]))
    return _page_verdict(content, PageQuestion(**asked["question"]))


def _hold_memory_to(most: int) -> None:
    """Hold this process to `most` bytes, or to its own hard limit when lower."""
    hard = resource.getrlimit(resource.RLIMIT_AS)[1]
    soft = most if hard == resource.RLIM_INFINITY else min(most, hard)
    resource.setrlimit(resource.RLIMIT_AS, (soft, hard))


def _memory_held() -> int:
    """The bytes of memory this process holds now."""
    with open("/proc/self/statm") as sizes:
        return int(sizes.read().split()[1]) * resource.getpagesize()


def main() -> None:
    """Answer the questions on standard input, one after another, until it closes."""
    # Of everything in the container, the kernel is to end this first when the
    # memory runs out, never the agent.
    with open("/proc/self/oom_score_adj", "w") as score:
        score.write("1000")
    while line := sys.stdin.buffer.readline():
        asked = json.loads(line)
        _hold_memory_to(asked["max_memory"])
        # The alarm's default is to end the process, whatever it is in the middle of.
        signal.setitimer(
            signal.ITIMER_REAL,
            max(0.0, asked["question"]["seconds"]) + _ALARM_GRACE_SECONDS,
        )
        try:
            verdict = _verdict(asked, sys.stdin.buffer.read(asked["size"]))
        except MemoryError:
            verdict = _failed(
                "The response takes over "
                f"{asked['max_memory'] >> 20} MiB of memory to read",
                "invalid_response",
            )
        signal.setitimer(signal.ITIMER_REAL, 0)
        answered = {
            "verdict": asdict(verdict),
            "fit": _memory_held() <= _MOST_HELD_BYTES,
        }
        sys.stdout.buffer.write(json.dumps(answered).encode() + b"\n")
        sys.stdout.buffer.flush()
