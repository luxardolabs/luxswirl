"""Judges what a check asserts of an answer (`app.shared.check_assertion`).

It runs in the agent itself, for a list its cost bounds, or in the process that reads
long answers (`_answer_query`), so it takes no time or memory limit of its own.
"""

import html
import json
import math
import re
from collections.abc import Sequence
from typing import Any

# The most a pattern costs in the agent itself: its own length times the length
# searched, times that again for each repeat (a repeat can start at every place and run
# to the end).
QUICK_SEARCH_COST = 10_000_000
_QUICK_CHARS = 64 * 1024
_QUICK_PATTERN_CHARS = 500
_REPEATS = frozenset("*+?{")
_WIDE_ESCAPE = re.compile(r"\\[uUN]")

# What would end or hide a line of text, written as JSON writes it.
_BREAKS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# The most of a value a failure quotes.
_SHOWN_CHARS = 200
# The most of a title that is read.
_TITLE_CHARS = 4096

# The first title of the page itself: not one in a comment, a script's text or a
# drawing. Whatever is opened and never closed runs to the end, so no input is read
# twice.
_TITLE = re.compile(
    r"<!--.*?(?:-->|\Z)"
    r"|<(script|style|svg|textarea|noscript|template|iframe)\b.*?(?:</\1|\Z)"
    r"|<title(?=[\s/>])[^>]*+(?:>(?P<title>.*?)(?:</title|\Z)|\Z)",
    re.I | re.S,
)

# What `re` raises for a pattern it cannot read or hold.
BAD_PATTERN = (re.error, OverflowError, RecursionError)


class UnreadablePatternError(Exception):
    """An assertion's pattern cannot be searched for; the message names it."""


def search_cost(pattern: str, chars: int) -> float:
    """What a search for `pattern` in so long a text costs; infinite for one with no
    bound. A group may be repeated, or hold choices that multiply, so none has one;
    nor has a set of characters past ASCII, which takes long to compile."""
    if "(" in pattern or chars > _QUICK_CHARS or len(pattern) > _QUICK_PATTERN_CHARS:
        return math.inf
    if "[" in pattern and (not pattern.isascii() or _WIDE_ESCAPE.search(pattern)):
        return math.inf
    repeats = sum(pattern.count(each) for each in _REPEATS)
    return len(pattern) * math.pow(max(chars, 1), 1 + min(repeats, 10))


def finds(number: int, pattern: str, text: str) -> bool:
    """Whether the `number`th assertion's `pattern` is found in `text`.

    Raises:
        UnreadablePatternError: It cannot be read.
    """
    try:
        return re.search(pattern, text) is not None
    except BAD_PATTERN as e:
        raise UnreadablePatternError(
            failure(number, f"the pattern {shown(pattern)} cannot be read: {e}")
        ) from e


def shown(value: str) -> str:
    """`value` as a failure quotes it: on one line, and never much of it. A quote in it
    stays as it is: written as `\\"`, the server would not see where a quoted password
    starts and ends, and would mask its first word alone."""
    cut = value[:_SHOWN_CHARS]
    line = _BREAKS.sub(lambda found: json.dumps(found[0])[1:-1], cut)
    return f'"{line}"' + ("..." if cut != value else "")


def shortened(message: str) -> str:
    """An error's own words, held to what is quoted of a value."""
    line = " ".join(message[: 2 * _SHOWN_CHARS].split())
    return line if len(line) <= _SHOWN_CHARS else f"{line[:_SHOWN_CHARS]}..."


def failure(number: int, text: str) -> str:
    """One failed assertion, named by its place in the check's list."""
    return f"Assertion {number}: {text}"


def page_title(text: str) -> str | None:
    """The page's title as a browser shows it: entities decoded, spaces collapsed."""
    for found in _TITLE.finditer(text):
        title = found["title"]
        if title is not None:
            return " ".join(html.unescape(title[:_TITLE_CHARS]).split())
    return None


def quick_on_page(chars: int, assertions: Sequence[dict[str, Any]]) -> bool:
    """Whether the whole list is bounded for a page of so many characters."""
    cost = sum(
        search_cost(entry["value"], chars)
        for entry in assertions
        if entry["op"] == "matches"
    )
    return chars <= _QUICK_CHARS and cost <= QUICK_SEARCH_COST


def _page_failure(number: int, entry: dict[str, Any], text: str | None) -> str | None:
    """What of the page is not as `entry` says; None when it is. `text` is the body,
    or the title, None for a page with none."""
    on, op, value = entry["on"], entry["op"], entry["value"]
    read = text or ""
    if op == "matches":
        holds = finds(number, value, read)
        said = f"the {on} does not match {shown(value)}"
    elif op == "contains":
        holds = value in read
        said = f"the {on} does not contain {shown(value)}"
    else:
        holds = value not in read
        said = f"the {on} contains {shown(value)}"
    if holds:
        return None
    if text is None:
        return f"{said}: the page has none"
    if on == "title":
        return f"{said}: it is {shown(text)}"
    return said if text else f"{said}: it is empty"


def page_failures(
    text: str, assertions: Sequence[dict[str, Any]]
) -> list[tuple[str, bool]]:
    """Each of `assertions` that the page `text` does not hold, in words, and whether
    it could be judged: a pattern that cannot be read hides none of the others."""
    title = (
        page_title(text) if any(each["on"] == "title" for each in assertions) else None
    )
    failures = []
    for number, entry in enumerate(assertions, start=1):
        read = title if entry["on"] == "title" else text
        try:
            failed = _page_failure(number, entry, read)
        # swallowed-exceptions: the failure is the check's result, sent with its reason.
        except UnreadablePatternError as e:
            failures.append((str(e), False))
            continue
        if failed:
            failures.append((failure(number, failed), True))
    return failures
