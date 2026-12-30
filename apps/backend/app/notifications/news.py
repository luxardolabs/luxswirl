"""What a notification's news is, in a word and a mark, and the one line that says it:
an email's subject.

The word is the alert's finding, not the check's status: a latency over its limit
and a certificate about to expire are found by checks that succeed. Word, emoji
and colour always go together, so that none has to be told by colour alone.
"""

import re
import unicodedata
from dataclasses import dataclass

from app.core.synthetic_result import FAILED as SYNTHETIC_FAILED
from app.core.target_origin import without_target
from app.models.enum_model import AlertNews, CheckType
from app.shared.credential_mask import mask_url_paths

# The longest reason a subject gives: with a name of ordinary length, what a mail
# reader shows of a line.
MAX_REASON = 80

_GREEN, _RED, _AMBER, _GREY = "#10b981", "#ef4444", "#b45309", "#4b5563"


@dataclass(frozen=True)
class NewsLook:
    """How one kind of news looks: its emoji on a mail reader's own background,
    its mark in white on `colour`."""

    emoji: str
    mark: str
    colour: str


_GOOD = NewsLook("✅", "✓", _GREEN)
_WARNING = NewsLook("⚠️", "⚠", _AMBER)

LOOKS: dict[AlertNews, NewsLook] = {
    AlertNews.DOWN: NewsLook("🔴", "✗", _RED),
    AlertNews.UP: _GOOD,
    AlertNews.SLOW: _WARNING,
    AlertNews.LATENCY: _WARNING,
    AlertNews.LATENCY_OK: _GOOD,
    AlertNews.CERTIFICATE: _WARNING,
    AlertNews.CERTIFICATE_OK: _GOOD,
    AlertNews.NO_DATA: NewsLook("⚪", "○", _GREY),
    AlertNews.REPORTING: _GOOD,
    AlertNews.OFFLINE: NewsLook("🔌", "🔌", _RED),
    AlertNews.ONLINE: _GOOD,
    AlertNews.PROBLEM: _WARNING,
    AlertNews.PROBLEM_OVER: _GOOD,
    AlertNews.NEW_HEARTBEAT: NewsLook("🆕", "+", _GREY),
}

# The news that is the status itself: a problem of LuxSwirl's own, an absence and its
# end, of which the check's result says nothing, and a check that is down, which
# another agent's result, or a newer one than the message tells of, can say.
STATUS_NEWS = frozenset(
    {
        AlertNews.DOWN,
        AlertNews.NO_DATA,
        AlertNews.REPORTING,
        AlertNews.OFFLINE,
        AlertNews.ONLINE,
        AlertNews.PROBLEM,
        AlertNews.PROBLEM_OVER,
        AlertNews.NEW_HEARTBEAT,
    }
)

# The news of LuxSwirl itself: its message names no target, agent or response time.
PLATFORM_NEWS = frozenset(
    {AlertNews.PROBLEM, AlertNews.PROBLEM_OVER, AlertNews.NEW_HEARTBEAT}
)

# What a detail of a certificate opens with; the word says it already.
CERTIFICATE_DETAIL = "SSL certificate "

# Characters that turn the direction of the text after them.
_DIRECTIONS = re.compile("[\u202a-\u202e\u2066-\u2069]")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_JOINER = "\u200d"
# What a letter before it is drawn with, by no category of its own: the vowels of
# Thai and Lao, the later parts of a Korean syllable, the voicing
# of a narrow Japanese one, a skin tone, a flag's tags.
_JOINED = re.compile(
    "[\u0e33\u0eb3\u1160-\u11ff\ud7b0-\ud7fb\uff9e\uff9f\U0001f3fb-\U0001f3ff\U000e0020-\U000e007f]"
)
# The combining class of the sign that binds an Indic letter to the next.
_VIRAMA = 9
# Two of these are one flag.
_HALF_FLAGS = re.compile("[\U0001f1e6-\U0001f1ff]+$")


def one_line(text: str) -> str:
    """`text` as one line that shows as it reads: no line break, no control
    character, nothing that turns the direction of what follows."""
    return " ".join(_CONTROLS.sub(" ", _DIRECTIONS.sub("", text)).split())


def _continues(character: str) -> bool:
    """Whether `character` belongs to the one before it: an accent, a variation
    or a part of `_JOINED`."""
    return (
        unicodedata.category(character) in ("Mn", "Mc", "Me")
        or _JOINED.match(character) is not None
    )


def _halves_a_flag(text: str, end: int) -> bool:
    """Whether a cut at `end` leaves half a flag."""
    halves = _HALF_FLAGS.search(text[:end])
    return (
        halves is not None
        and len(halves[0]) % 2 == 1
        and _HALF_FLAGS.match(text[end]) is not None
    )


def shortened(text: str, limit: int = MAX_REASON) -> str:
    """`text` in at most `limit` characters, cut between two of them as a person
    counts them, never inside one."""
    if len(text) <= limit:
        return text
    end = limit - 1
    while end and (
        _continues(text[end])
        or _JOINER in (text[end], text[end - 1])
        or unicodedata.combining(text[end - 1]) == _VIRAMA
    ):
        end -= 1
    if _halves_a_flag(text, end):
        end -= 1
    return text[: end or limit - 1].rstrip() + "…"


def latency_text(latency_ms: float) -> str:
    """A latency as a person reads it: `2,300 ms`, `0.42 ms`."""
    if latency_ms >= 10:
        return f"{latency_ms:,.0f} ms"
    return f"{latency_ms:.2f}".rstrip("0").rstrip(".") + " ms"


def error_reason(
    error: str | None, viewer_error: str | None, check_type: str, target: str
) -> str:
    """Why a check is down, from its error: every address in it cut to its host
    and every credential masked, since a subject is shown where its message is not
    (a locked screen, a mail server's log). A browser script's error is text of
    the pages it opened, so its failure's type alone is said."""
    if viewer_error and viewer_error.startswith(SYNTHETIC_FAILED):
        return viewer_error
    if not error:
        return ""
    if check_type == CheckType.SYNTHETIC:
        # A row of a release that did not say the type.
        return SYNTHETIC_FAILED
    return mask_url_paths(without_target(error, target) if target else error)
