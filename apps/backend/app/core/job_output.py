"""
The end of what a job sends when it says that it failed.

A log's end says why the job failed, so that is what is kept. Whoever holds the job's
address writes it, and it goes out with alerts: it is text alone, and is shown as the
job's own words, never as a link or as markup.
"""

import re
from collections.abc import AsyncIterator

from app.core.credential_mask import mask_credentials, mask_url_paths

# How much of the end is kept, in bytes.
KEPT_BYTES = 4096
# How much is read to find the end. A web server in front refuses a larger body itself.
MOST_READ_BYTES = 16 * 1024 * 1024

# What a terminal reads as an instruction (a color, a moved cursor, a title), and every
# control or direction character but a tab and a line break.
_TERMINAL = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(?:\x07|\x1b\\)|.)?"
)
_CONTROL = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


class LastBytes:
    """The end of a body as it arrives: never more of it in memory than one of its
    chunks beside what is kept."""

    def __init__(self) -> None:
        self._end = b""
        self._read = 0

    async def read(self, chunks: AsyncIterator[bytes]) -> None:
        """Read `chunks` to their end, or to the most that is read."""
        async for chunk in chunks:
            self._read += len(chunk)
            self._end = (self._end + chunk[-KEPT_BYTES:])[-KEPT_BYTES:]
            if self._read >= MOST_READ_BYTES:
                return

    def text(self) -> str | None:
        """What was read, as it is stored; None when it says nothing."""
        return _storable(self._end, cut=self._read > len(self._end))


def _storable(end: bytes, *, cut: bool) -> str | None:
    text = end.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", _TERMINAL.sub("", text))
    if cut:
        # The line the cut falls in could begin inside a password, which no longer
        # reads as one: it goes, unless it is all there is.
        _, newline, whole_lines = text.partition("\n")
        text = whole_lines if newline and whole_lines.strip() else text
    return mask_credentials(text).strip() or None


def output_to_send(output: str | None) -> str | None:
    """A job's `output` as a notification carries it, and the log of notifications
    keeps it: each web address cut to its host, which is where a token sits."""
    return mask_url_paths(output)


def without_links(output: str) -> str:
    """`output` with no web address a mail reader makes a link of by itself."""
    return output.replace("://", "[:]//").replace("www.", "www[.]")
