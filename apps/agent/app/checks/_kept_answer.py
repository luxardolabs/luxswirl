"""What of a failed check's answer is sent with its result, for a check set to keep it.

An answer can hold personal data or a token, so nothing is sent unless the check's
`keep_failed_answer` says so. The server drops what comes for any other check.
"""

import codecs
from typing import Any

import httpx

from app.checks._charset import declared_charset, header_charset

# The most of an answer kept: its first bytes, which hold an error page's words.
KEPT_BYTES = 4096


def kept_answer(config: dict[str, Any], response: httpx.Response) -> dict[str, str]:
    """The start of a failed check's answer, as the result's `response_data`; nothing
    for a check not set to keep it, or for an empty answer."""
    start = response.content[:KEPT_BYTES]
    if config.get("keep_failed_answer") is not True or not start:
        return {}
    charset = header_charset(response) or declared_charset(start)
    # A character the cut divides is left out, not replaced.
    decoder = codecs.getincrementaldecoder(charset)(errors="replace")
    try:
        return {"response_data": decoder.decode(start)}
    except UnicodeError:
        # UTF-16 and UTF-32 read bit by bit refuse a text without its first mark,
        # whatever is asked of errors.
        return {"response_data": start.decode(charset, errors="replace")}
