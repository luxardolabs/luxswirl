"""What a check asks of an answer: a JSONata query compared with the expected value,
or a search for a pattern.

A query, or a pattern with a repeat in it, can take minutes over a few kilobytes, and
nothing stops Python in the middle of one: not a cancelled task, nor a query's own
timeout, which looks only between two steps. So a question is answered in the agent
itself (`quick_verdict`) only when it is bounded by its shape: a query of steps that
each read the answer once, a pattern with little to repeat over. Every other one is
answered by a process that can be killed (`_answer_process`), which runs this file as
its program. It imports nothing of the agent for that: that process starts in a few
hundredths of a second and holds nothing it does not need.
"""

import json
import math
import re
import resource
import signal
import sys
from dataclasses import asdict, dataclass
from typing import Any, Literal

import jsonata

# The most of an answer, and of a query's text, that is read in the agent itself.
_QUICK_BYTES = 64 * 1024
_QUICK_PATH_CHARS = 500
# The most a query costs there: the answer's bytes times the query's parts, each
# part reading the answer at most once.
_QUICK_QUERY_COST = 200_000
# The most a pattern costs there: its own length times the length searched, times
# that again for each repeat (a repeat can start at every place and run to the end).
_QUICK_SEARCH_COST = 10_000_000
_QUICK_PATTERN_CHARS = 500
_REPEATS = frozenset("*+?{")

# The binary operators and functions that read what they are given once.
_READS_ONCE = frozenset(
    {"=", "!=", "<", "<=", ">", ">=", "and", "or", "+", "-", "*", "/", "%", "&"}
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
    """Whether what `path` finds in a JSON answer compares with `expected`."""

    path: str
    expected: Any
    comparison: str
    # What is left of the run's time: the query ends itself past it.
    seconds: float


@dataclass(frozen=True)
class TextQuestion:
    """Whether `pattern` is found in an answer read as `encoding`."""

    pattern: str
    encoding: str
    seconds: float


type Question = JsonQuestion | TextQuestion


@dataclass(frozen=True)
class Verdict:
    """The answer to a question: `failure` names the kind of a failed one (a
    `CheckFailureKind` value)."""

    success: bool
    error: str | None = None
    failure: Failure | None = None


# jsonata's code for a query that ran past its time.
_QUERY_TIMED_OUT = "D1012"

# What `re` raises for a pattern it cannot read or hold.
_BAD_PATTERN = (re.error, OverflowError, RecursionError)


class JSONPathError(Exception):
    """Exception for JSON path resolution errors."""


def _failed(error: str, failure: Failure) -> Verdict:
    return Verdict(False, error[:_MAX_ERROR_CHARS], failure)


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


def _is_quick_query(size: int, path: str) -> bool:
    """Whether the query `path` of an answer of `size` bytes is bounded."""
    if size > _QUICK_BYTES or len(path) > _QUICK_PATH_CHARS:
        return False
    if not path:
        return True
    try:
        parts = _query_parts(jsonata.Jsonata(path).ast)
    # swallowed-exceptions: a query that does not parse is refused at once, by name,
    # wherever it is run.
    except Exception:
        return True
    return size * parts <= _QUICK_QUERY_COST


def _is_quick_search(pattern: str, text_chars: int) -> bool:
    """Whether a search for `pattern` in so long a text is bounded. A group may be
    repeated, or hold choices that multiply, so none is."""
    if (
        "(" in pattern
        or text_chars > _QUICK_BYTES
        or len(pattern) > _QUICK_PATTERN_CHARS
    ):
        return False
    repeats = sum(pattern.count(each) for each in _REPEATS)
    cost = len(pattern) * math.pow(max(text_chars, 1), 1 + min(repeats, 10))
    return cost <= _QUICK_SEARCH_COST


def _resolve_json_path(json_data: Any, path: str, seconds: float) -> Any:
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

    Returns:
        The value(s) returned by the query

    Raises:
        JSONPathError: If the query cannot be resolved or is invalid
        TimeoutError: It ran past `seconds`
    """
    # Handle empty path - return entire document
    if not path:
        return json_data

    try:
        # Compile and evaluate the JSONata expression
        expr = jsonata.Jsonata(path, timeout=max(0, int(seconds * 1000)))
        return expr.evaluate(json_data)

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
    except _BAD_PATTERN as e:
        return _failed(str(e), "invalid_config")
    # swallowed-exceptions: the failure is the check's result, sent with its reason.
    except Exception as e:
        return _failed(str(e), "unknown_error")
    if success:
        return Verdict(True)
    known = question.comparison in _COMPARISONS
    return _failed(error or "", "content_mismatch" if known else "invalid_config")


def _json_verdict(content: bytes, question: JsonQuestion, *, quick: bool) -> Verdict:
    """The verdict on a JSON answer.

    Raises:
        _NotQuickError: `quick` was asked, and the comparison is not bounded.
        MemoryError: It takes more memory than its process may use.
    """
    try:
        parsed = json.loads(content)
    except MemoryError:
        raise
    # swallowed-exceptions: the failure IS the check result, sent with its reason.
    except Exception as e:
        return _failed(f"Failed to parse response as JSON: {e}", "invalid_response")
    try:
        actual = _resolve_json_path(parsed, question.path, question.seconds)
    except JSONPathError as e:
        return _failed(f"JSON path error: {e}", "invalid_response")
    except TimeoutError as e:
        return _failed(str(e), "timeout_error")
    if quick and question.comparison == "regex":
        searched = isinstance(actual, str) and isinstance(question.expected, str)
        if searched and not _is_quick_search(question.expected, len(actual)):
            raise _NotQuickError
    return _compared(actual, question)


def _text_verdict(content: bytes, question: TextQuestion) -> Verdict:
    """The verdict on an answer's text."""
    text = content.decode(question.encoding, errors="replace")
    try:
        found = re.search(question.pattern, text) is not None
    except _BAD_PATTERN as e:
        return _failed(str(e), "invalid_config")
    if found:
        return Verdict(True)
    return _failed(
        f"Content does not match regex: {question.pattern}", "content_mismatch"
    )


class _NotQuickError(Exception):
    """The question is not bounded: it is for a process of its own."""


def quick_verdict(content: bytes, question: Question) -> Verdict | None:
    """The verdict on a question bounded by its shape, or None for any other."""
    if isinstance(question, TextQuestion):
        if not _is_quick_search(question.pattern, len(content)):
            return None
        return _text_verdict(content, question)
    if not _is_quick_query(len(content), question.path):
        return None
    try:
        return _json_verdict(content, question, quick=True)
    except _NotQuickError:
        return None


def encoded_question(question: Question, size: int, max_memory: int) -> bytes:
    """The line that asks `question` of the answer of `size` bytes that follows it."""
    kind = "json" if isinstance(question, JsonQuestion) else "text"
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
        return _json_verdict(content, JsonQuestion(**asked["question"]), quick=False)
    return _text_verdict(content, TextQuestion(**asked["question"]))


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


if __name__ == "__main__":
    main()
