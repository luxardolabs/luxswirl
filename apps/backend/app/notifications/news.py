"""What a notification's news is, in a word and a mark, and the one line that says it:
an email's subject.

The word is the alert's finding, not the check's status: a latency over its limit
and a certificate about to expire are found by checks that succeed. Word, emoji
and colour always go together, so that none has to be told by colour alone.
"""

import re
import unicodedata
from dataclasses import dataclass

from app.core.credential_mask import mask_url_paths
from app.core.synthetic_result import FAILED as SYNTHETIC_FAILED
from app.core.target_origin import without_target
from app.models.enum_model import AlertNews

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
}

# The news of an absence and of its end: the check's own status is not known.
SILENCE_NEWS = frozenset(
    {
        AlertNews.NO_DATA,
        AlertNews.REPORTING,
        AlertNews.OFFLINE,
        AlertNews.ONLINE,
    }
)

# What a detail of a certificate opens with; the word says it already.
CERTIFICATE_DETAIL = "SSL certificate "

# Characters that turn the direction of the text after them.
_DIRECTIONS = re.compile("[\u202a-\u202e\u2066-\u2069]")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_JOINER = "\u200d"


def one_line(text: str) -> str:
    """`text` as one line that shows as it reads: no line break, no control
    character, nothing that turns the direction of what follows."""
    return " ".join(_CONTROLS.sub(" ", _DIRECTIONS.sub("", text)).split())


def _continues(character: str) -> bool:
    """Whether `character` belongs to the one before it: an accent, a variation
    or a skin tone."""
    return (
        unicodedata.category(character) in ("Mn", "Mc", "Me")
        or "\U0001f3fb" <= character <= "\U0001f3ff"
    )


def shortened(text: str, limit: int = MAX_REASON) -> str:
    """`text` in at most `limit` characters, cut between two of them as a person
    counts them, never inside one."""
    if len(text) <= limit:
        return text
    end = limit - 1
    while end and (_continues(text[end]) or _JOINER in (text[end], text[end - 1])):
        end -= 1
    return text[: end or limit - 1].rstrip() + "…"


def latency_text(latency_ms: float) -> str:
    """A latency as a person reads it: `2,300 ms`, `0.42 ms`."""
    if latency_ms >= 10:
        return f"{latency_ms:,.0f} ms"
    return f"{latency_ms:.2f}".rstrip("0").rstrip(".") + " ms"


def error_reason(error: str | None, viewer_error: str | None, target: str) -> str:
    """Why a check is down, from its error: every address in it cut to its host
    and every credential masked, since a subject is shown where its message is not
    (a locked screen, a mail server's log). A browser script's error is text of
    the pages it opened, so its failure's type alone is said."""
    if viewer_error and viewer_error.startswith(SYNTHETIC_FAILED):
        return viewer_error
    if not error:
        return ""
    return mask_url_paths(without_target(error, target) if target else error)
