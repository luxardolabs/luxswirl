# luxarch:safe-redirect asset v5 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit safe-redirect`.
"""The one safe-redirect helper (FLEET-AUTH-SESSION-STANDARD §6).

Every user-supplied redirect target (`next`, `return_to`, a `Referer` fallback) goes through
``safe_redirect_target`` before it reaches ``RedirectResponse``, a ``Location`` header or an HTMX
``HX-Redirect`` / ``HX-Location``. It returns the value only when it is a path on THIS site, and
the default otherwise, so a link such as ``/login?next=//evil.example`` cannot send a signed-in
user anywhere else. ``fw.redirect_target_safe`` recognises this function by its import, not its name.

    from app.core.safe_redirect import safe_redirect_target

    return RedirectResponse(safe_redirect_target(next), status_code=303)

An OAuth ``redirect_uri`` is a different check: it is matched exactly against the registered list.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

DEFAULT_TARGET = "/"
_DECODE_ROUNDS = 5  # a path still changing after this many percent-decodes is refused
_DOT_SEGMENTS = frozenset({".", ".."})


def _dot_segment(path: str) -> bool:
    """Whether a path holds a `.` or `..` segment. A backslash separates segments too (browsers
    read it as `/`), and a segment ends at a `?`, `#` or `;` that a decoded path may carry."""
    for segment in re.split(r"[/\\]", path):
        if re.split(r"[?#;]", segment, maxsplit=1)[0] in _DOT_SEGMENTS:
            return True
    return False


def _path_resolves_elsewhere(value: str) -> bool:
    """Whether the path part of `value` (before the first `?` or `#`) holds a dot segment at any
    percent-decoding depth, or is still changing after `_DECODE_ROUNDS` decodes."""
    path = re.split(r"[?#]", value, maxsplit=1)[0]
    for _ in range(_DECODE_ROUNDS):
        if _dot_segment(path):
            return True
        decoded = unquote(path)
        if decoded == path:
            return False
        path = decoded
    return _dot_segment(path) or unquote(path) != path


def safe_redirect_target(value: object, default: str = DEFAULT_TARGET) -> str:
    """``value`` when it is a path on this site (``/account``, ``/items?page=2``), else ``default``.

    Refused: anything that is not a string; a scheme or host (``https://x``, ``//x``); a backslash,
    which browsers read as a slash (``/\\x``); control characters and anything outside printable ASCII (the value goes into a header); and the same tricks once
    percent-decoded (``/%2F%2Fx``). Also refused: a path holding a ``.`` or ``..`` segment at any
    percent-decoding depth (``/app/./x``, ``/a/../x``, ``/app/%2e/x``, ``/app/%252e/x``), because
    the browser resolves it and lands on a path other than the one a server-side check saw; and a
    path still changing after ``_DECODE_ROUNDS`` decodes. Only the path is judged once decoded: the
    query and fragment go out as sent, still percent-encoded, where neither a dot
    (``/search?q=../x``) nor an encoded newline or backslash (``/events?name=a%0Ab``) can change
    where the browser goes, so they are kept. A raw one is still refused anywhere in the value.
    """
    if not isinstance(value, str):
        return default
    v = value.strip()
    # What is returned goes into a header (`Location`, HTMX `HX-Redirect`), which must be latin-1:
    # a raw path holding U+2028 LINE SEPARATOR passes every check below and would 500 the HX-Redirect. A
    # path a browser sends is
    # percent-encoded ASCII, so anything outside printable ASCII (space included) is refused; an
    # encoded non-ASCII path (`/caf%C3%A9`) is still a path.
    if any(not 0x21 <= ord(c) <= 0x7E for c in v):
        return default
    if "\\" in v:
        return default
    # The scheme, authority and path are judged decoded, the query and fragment as sent. A
    # browser may read a decoded `\` or CR/LF in the path as a slash or a header break; in the query
    # they stay encoded on the wire, so decoding the whole value would refuse a same-site filter value.
    path = re.split(r"[?#]", v, maxsplit=1)[0]
    for candidate in (v, unquote(path)):
        if not candidate.startswith("/") or candidate.startswith("//"):
            return default
        if "\\" in candidate or any(ord(c) < 0x20 or ord(c) == 0x7F for c in candidate):
            return default
        parts = urlsplit(candidate)
        if parts.scheme or parts.netloc:
            return default
    if _path_resolves_elsewhere(v):
        return default
    return v
