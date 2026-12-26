"""Which charset an answer's text is read by."""

import codecs
import re
from typing import TYPE_CHECKING

# Never when it runs: the process that reads long answers takes this module without it.
if TYPE_CHECKING:
    import httpx

_HOST_NAME_CODECS = frozenset({"idna", "punycode"})
# How far into a page a browser looks for the charset it declares.
_DECLARED_WITHIN = 1024
# Each run of spaces is taken whole, so no page makes it start again.
_DECLARED = re.compile(
    rb"<meta\b[^<>]*?\bcharset\s*+=\s*+[\"']?\s*+([\w.:-]{1,40})", re.I
)


def reads_as_text(charset: str) -> bool:
    """Whether an answer may be decoded with the `charset` it names. Python also has
    codecs that are no charset: `zlib` and `bz2` would unpack the body, past every
    limit on it, and the two that spell host names take the square of its length."""
    try:
        # As the body is decoded: a letter that fills no character (UTF-16) is
        # replaced, and a codec that refuses all text (`undefined`) raises still.
        b"a".decode(charset, errors="replace")
    except UnicodeError, LookupError:
        return False
    return codecs.lookup(charset).name not in _HOST_NAME_CODECS


def declared_charset(content: bytes) -> str:
    """The charset a page declares in its own `<meta>`, else UTF-8: what an answer
    whose headers name none is read by."""
    found = _DECLARED.search(content[:_DECLARED_WITHIN])
    if found is None:
        return "utf-8"
    name = found[1].decode("ascii", errors="replace")
    # The declaration was read as ASCII, so the page is in neither of these.
    if name.lower().startswith(("utf-16", "utf-32")) or not reads_as_text(name):
        return "utf-8"
    return name


def header_charset(response: httpx.Response) -> str | None:
    """The charset the answer's headers name, or None: httpx says UTF-8 for one that
    names none, whatever the page declares."""
    return response.encoding if response.charset_encoding else None


def answer_text(content: bytes, charset: str | None) -> str:
    """`content` as text, by the `charset` its headers name, if any; what does not
    decode is replaced."""
    return content.decode(charset or declared_charset(content), errors="replace")
