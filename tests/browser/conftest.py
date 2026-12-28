# luxarch:browser-smoke-suite asset v6 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit browser-smoke-suite`.
"""Browser smoke: Chromium over every page of the deployed dev stack (tests/browser/conftest.py).

Emitted by `luxarch --emit browser-smoke-suite`; the guard's file, re-emitted, never hand-edited. Your
settings, sign-in and journeys live in journeys.py beside it. `make smoke-browser` (luxarch --emit
browser-smoke) runs `pytest test_pages.py journeys.py` in the runner image against SMOKE_URL.
Anywhere else (the app's own suite, which collects tests/), the run names no pages file: this conftest
then leaves test_pages.py and journeys.py out of collection and imports neither them nor Playwright, and
any other test file in this directory is collected and judged as usual (its skips are pytest's own).

Signing in is Playwright's documented pattern (https://playwright.dev/python/docs/auth): for each role
in journeys.ROLES, `journeys.sign_in` logs in once per run through the app's real sign-in form with
that role's dev-stack test user, and the signed-in browser state it leaves is saved and reused by every
test of that role. sign_in's parameters after the page declare the credentials it takes, from the
environment: `user` (SMOKE_BROWSER_<ROLE>_USER) and `password` (SMOKE_BROWSER_<ROLE>_PASSWORD), or
`password` alone for a sign-in with no user name (a PIN). sign_in ends by waiting for something only a
signed-in person sees, so a failed login is never saved. A role missing any credential its sign_in
takes fails the run: a declared role is never skipped.

Each page (test_pages.py, one test per path) is visited signed out, then once per role. It FAILs on:
- a status of 400 or more, of the answer it loads with or of any document its main frame navigates to
  while it is watched (a script or meta refresh that lands on an error);
- a console `error` or failed `console.assert`; an uncaught exception or rejection, one the page's own
  handler cancels included; a request that failed; a stylesheet, script, image or font answered with
  an HTML page; a subresource, HTMX swap or service-worker request answered with 400 or more; from any
  page or worker of its browser context, while it loads, settles (network idle, no element carrying
  htmx's `htmx-request` class), is scrolled to its end and watched for DWELL_SECONDS more;
- an axe-core violation of impact `serious` or `critical`, in any frame, before the scroll and after
  the dwell (journeys.AXE_FAIL_IMPACTS may add more, never fewer);
- with a pinned certificate (SMOKE_BROWSER_SPKI), a certificate that does not name SMOKE_URL's host or
  is out of date.
A page is the page asked for only when the browser ends on exactly the URL it asked for. Signed out, a
page that answers 401/403 or ends anywhere else is GATED: it is then judged signed in, as each role,
and FAILs when no role is declared or when a role is still refused or sent elsewhere. A page that is
a page signed out FAILs when a role is refused or sent elsewhere, unless journeys.FORWARDS_SIGNED_IN
says why; it is judged where it lands. A page only some roles may open is declared in journeys.PAGES_FOR
with those roles: signed out it must be gated, each of them must open it, and every other role must be
refused it (401, 403 or sent elsewhere). Not judged: a `sign_in` that checks nothing, on an app
whose gated pages a cookie anyone gets opens; a session the app ends during the run. A page the browser does not take as HTML (by its content type, or, with none, by what the browser made of it) is judged on its status, its uncaught exceptions and its failed requests, never its console: Chromium's own XML viewer styles a document inline, and a strict CSP refuses that on the console. An HTML FRAGMENT
(what htmx swaps into a page) is declared in journeys.FRAGMENTS with the reason, never inferred from
what the server sent: it is judged as any page, with axe over the whole document, except that axe's
page-level rules (a lang, a title, landmarks, a first heading, a skip link) are turned off for it;
every other rule, a timed meta refresh included, still runs. It is named in the summary and is not a
page judged. A declared fragment that answers a whole document FAILs: the declaration is wrong. It is
a whole document when the bytes the server sent hold a doctype or an <html>, <head> or <body> start
tag anywhere, in any case (read when the response arrives, before any script runs; a body that cannot
be read is not known to be a fragment), or when the tree the browser parsed holds a doctype or an
<html> carrying an attribute. A route whose answer is FastAPI's own
422 for a missing query parameter (every error in its `detail` a missing `query` value) needs a query
string: it is named in the summary and not judged; judge it with its query in a journey. A run in
which no page judged was HTML FAILs. A skipped test fails the run. A failing test keeps a Playwright trace in
SMOKE_BROWSER_OUT. No pixel or visual diffing. Not seen: what happens later than DWELL_SECONDS
after the scroll is not seen; a sign-in form served at the asked-for path with a 200 is judged as that
page; the certificate's subject is read from its common name; a whole page declared a fragment and written
with none of a doctype, <html>, <head> or <body> is read exactly as a fragment; a fragment whose text
holds one of those start tags (in a comment, or a script's string) is read as a whole document.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
import os
import re
import time
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest

# The runner names the pages file (`make smoke-browser`). Anywhere else, such as the app's own suite
# collecting tests/, this directory's two browser files are not collected and nothing here imports
# them or Playwright; any other test file beside them is collected as usual, and this file's run-wide
# verdicts (a skip fails the run, no HTML page judged) stay out of that suite.
IN_RUNNER = bool(os.environ.get("SMOKE_BROWSER_PAGES_FILE", "").strip())
collect_ignore = [] if IN_RUNNER else ["test_pages.py", "journeys.py"]


def journeys() -> ModuleType:
    """The repo's own journeys.py beside this file: its settings, sign_in and journeys."""
    return importlib.import_module("journeys")


if TYPE_CHECKING:
    from playwright.sync_api import (
        Browser,
        BrowserContext,
        ConsoleMessage,
        Page,
        Request,
        Response,
        WebError,
    )

# axe impacts, least to most severe; serious and critical always fail a page
IMPACTS = ("minor", "moderate", "serious", "critical")
FLOOR = frozenset({"serious", "critical"})
# how long a page is watched after it settled and was scrolled to its end
DWELL_SECONDS = 3
# a base64 SHA-256 digest, as Chromium's --ignore-certificate-errors-spki-list takes it
_SPKI = re.compile(r"[A-Za-z0-9+/]{43}=")
# one Chromium host-resolver rule: `MAP <host[:port]> <target[:port]>` or `EXCLUDE <host>`
_RULE = re.compile(r"(?:MAP\s+[^\s,]+\s+[^\s,]+|EXCLUDE\s+[^\s,]+)")
# a role's name: it names its credentials' environment variables
_ROLE = re.compile(r"[a-z][a-z0-9_]*")
_HTML = ("text/html", "application/xhtml+xml")
# the content type the browser gave the document it shows
_DOCUMENT_TYPE = "() => document.contentType"
_HTMX_IDLE = (
    "() => !window.htmx || document.querySelectorAll('.htmx-request').length === 0"
)
# axe over the whole document, with the rules named in its argument turned off (none for a page)
_AXE_RUN = (
    "async (off) => (await axe.run(document, {resultTypes: ['violations'], rules:"
    " Object.fromEntries(off.map((r) => [r, {enabled: false}]))})).violations"
)
# axe's page-level rules: each judges a document, never what htmx swaps into one. Off for a declared
# fragment, and only these: meta-refresh, meta-viewport and every content rule still run.
PAGE_LEVEL_RULES = (
    "html-has-lang",
    "html-lang-valid",
    "document-title",
    "landmark-one-main",
    "page-has-heading-one",
    "region",
    "bypass",
)
# what only a whole document holds in the bytes the server sent: a doctype, or an <html>, <head> or
# <body> start tag, anywhere, in any case (NUL bytes dropped first, so a UTF-16 body reads the same)
_DOCUMENT_TAG = re.compile(rb"<!doctype|<(?:html|head|body)(?![\w-])", re.IGNORECASE)
# what only a whole document leaves in the tree the browser parsed: a doctype, or an <html> carrying
# an attribute (`lang`). A fragment parsed on its own has neither.
_WHOLE_DOCUMENT = (
    "() => document.doctype !== null || document.documentElement.attributes.length > 0"
)
_TO_THE_END = "() => window.scrollTo(0, document.documentElement.scrollHeight)"
# Before any page script: an `error` / `unhandledrejection` listener in the capture phase, so a page
# whose own handler cancels the event (preventDefault, `onerror` returning true) still reports it. A
# resource that fails to load is not a script error (its target is the element), and is judged by its
# response instead.
_BINDING = "__luxarchSmokeError"
_ERROR_HOOK = (
    "(() => { const send = (m) => { try { window.__luxarchSmokeError(String(m)); } catch (_) {} };"
    " window.addEventListener('error', (e) => { if (!e.target || e.target === window)"
    " send((e.error && e.error.stack) || e.message); }, true);"
    " window.addEventListener('unhandledrejection', (e) =>"
    " send((e.reason && e.reason.stack) || e.reason), true); })()"
)
# subresources that are never a page: answered with HTML, they are an app's fallback page
_NOT_PAGES = frozenset({"stylesheet", "script", "image", "font"})
_FAILED = pytest.StashKey[bool]()
_SUMMARY: list[str] = []
_SKIPPED: list[str] = []
_JUDGED = {"html": 0}
_EVIDENCE = {"n": 0}


def setting(name: str) -> str:
    """One of the block's settings, from the container's environment."""
    return os.environ.get(name, "").strip()


def base_url() -> str:
    """SMOKE_URL: the deployed dev stack's origin, with no path. Required."""
    url = setting("SMOKE_URL").rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        msg = f"SMOKE_URL is {url!r}, not an http(s) address of the deployed dev stack"
        raise ValueError(msg)
    if parts.path or parts.query or parts.fragment:
        msg = f"SMOKE_URL is {url!r}: the pages are paths from the stack's root, so it is an origin alone"
        raise ValueError(msg)
    return url


def timeout_ms() -> float:
    """SMOKE_BROWSER_TIMEOUT seconds, as Playwright's milliseconds."""
    raw = setting("SMOKE_BROWSER_TIMEOUT") or "30"
    if not raw.isdigit() or int(raw) < 1:
        msg = f"SMOKE_BROWSER_TIMEOUT is {raw!r}, not a whole number of seconds"
        raise ValueError(msg)
    return int(raw) * 1000.0


def out_dir() -> Path:
    """SMOKE_BROWSER_OUT: where a failing test's trace is kept."""
    out = setting("SMOKE_BROWSER_OUT")
    if not out:
        msg = "SMOKE_BROWSER_OUT is not set: run the suite with make smoke-browser"
        raise ValueError(msg)
    return Path(out)


def read_pages(text: str) -> list[str]:
    """The pages to visit, one path per line, in order, each once. None is nothing to judge."""
    out: list[str] = []
    for line in text.splitlines():
        path = line.strip()
        if not path:
            continue
        if not path.startswith("/") or path.startswith("//"):
            msg = f"{path!r} is not a path on the stack (it must start with one `/`)"
            raise ValueError(msg)
        if path not in out:
            out.append(path)
    if not out:
        msg = "no page to visit, so there is nothing to judge"
        raise ValueError(msg)
    return out


def spki_args(value: str) -> list[str]:
    """Chromium's pin of the dev certificate's key, from SMOKE_BROWSER_SPKI: that key and no other."""
    hashes = value.split()
    bad = [h for h in hashes if not _SPKI.fullmatch(h)]
    if bad:
        msg = f"SMOKE_BROWSER_SPKI holds {bad[0]!r}, not a base64 SHA-256 digest of a public key"
        raise ValueError(msg)
    return (
        [f"--ignore-certificate-errors-spki-list={','.join(hashes)}"] if hashes else []
    )


def map_args(value: str) -> list[str]:
    """Chromium's host-resolver rules from SMOKE_BROWSER_MAP: the URL, TLS name and Host header stay."""
    if not value:
        return []
    rules = [r.strip() for r in value.split(",")]
    bad = [r for r in rules if not _RULE.fullmatch(r)]
    if bad:
        msg = f"SMOKE_BROWSER_MAP holds {bad[0]!r}, not `MAP <host> <target>` or `EXCLUDE <host>`"
        raise ValueError(msg)
    return [f"--host-resolver-rules={', '.join(rules)}"]


def launch_args() -> list[str]:
    return [
        *spki_args(setting("SMOKE_BROWSER_SPKI")),
        *map_args(setting("SMOKE_BROWSER_MAP")),
    ]


def _reasons(name: str, raw: object) -> dict[str, str]:
    """A journeys.py setting of {path: reason}: every entry says why."""
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in raw.items()
    ):
        msg = f"journeys.{name} is not a dict of {{path: reason}}, each with a reason"
        raise TypeError(msg)
    return dict(raw)


def skip_pages() -> dict[str, str]:
    """journeys.SKIP_PAGES: {path: why it is not visited}."""
    return _reasons("SKIP_PAGES", getattr(journeys(), "SKIP_PAGES", {}))


def fragments() -> dict[str, str]:
    """journeys.FRAGMENTS: {path: why it answers an HTML fragment (what htmx swaps in), not a page}."""
    return _reasons("FRAGMENTS", getattr(journeys(), "FRAGMENTS", {}))


def forwards_signed_in() -> dict[str, str]:
    """journeys.FORWARDS_SIGNED_IN: {path: why it sends a signed-in person elsewhere}."""
    return _reasons("FORWARDS_SIGNED_IN", getattr(journeys(), "FORWARDS_SIGNED_IN", {}))


def pages_for() -> dict[str, tuple[str, ...]]:
    """journeys.PAGES_FOR: {path: the roles that may open it}; every other role must be refused."""
    raw = getattr(journeys(), "PAGES_FOR", {})
    if not isinstance(raw, dict) or not all(
        isinstance(path, str)
        and isinstance(only, tuple | list | set | frozenset)
        and only
        and all(r in roles() for r in only)
        for path, only in raw.items()
    ):
        msg = f"journeys.PAGES_FOR is not a dict of {{path: (role, ...)}}, its roles from ROLES {roles()}"
        raise TypeError(msg)
    return {path: tuple(r for r in roles() if r in only) for path, only in raw.items()}


def fail_impacts(declared: object) -> frozenset[str]:
    """The axe impacts that fail a page: the floor, plus what journeys.AXE_FAIL_IMPACTS adds."""
    if not isinstance(declared, set | frozenset | list | tuple) or not all(
        isinstance(i, str) for i in declared
    ):
        msg = "journeys.AXE_FAIL_IMPACTS is not a set of axe impacts"
        raise TypeError(msg)
    unknown = sorted(set(declared) - set(IMPACTS))
    if unknown:
        msg = f"journeys.AXE_FAIL_IMPACTS names {unknown[0]!r}, not an axe impact {IMPACTS}"
        raise ValueError(msg)
    return frozenset(declared) | FLOOR


def roles() -> tuple[str, ...]:
    """journeys.ROLES: the signed-in roles every page is judged as, each with a dev-stack test user."""
    raw = getattr(journeys(), "ROLES", ())
    if not isinstance(raw, tuple | list) or not all(
        isinstance(r, str) and _ROLE.fullmatch(r) for r in raw
    ):
        msg = "journeys.ROLES is not a tuple of role names (lower case: `member`, `admin`)"
        raise TypeError(msg)
    return tuple(dict.fromkeys(raw))


# what sign_in may take after the page: each names the role's environment variable
_CREDENTIALS = {"user": "USER", "password": "PASSWORD"}
_SIGN_INS = (("user", "password"), ("password",))


def takes(sign_in: object) -> tuple[str, ...]:
    """The credentials `sign_in` declares after the page, by its parameters: (page, user, password),
    or (page, password) for a sign-in with no user name. Any other shape is refused, never guessed."""
    if not callable(sign_in):
        msg = "journeys.sign_in is not a function"
        raise TypeError(msg)
    params = list(inspect.signature(sign_in).parameters.values())
    positional = (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
    names = tuple(p.name for p in params[1:])
    if (
        not params
        or params[0].kind not in positional
        or any(
            p.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params[1:]
        )
        or any(p.default is not inspect.Parameter.empty for p in params)
        or tuple(sorted(names)) not in {tuple(sorted(s)) for s in _SIGN_INS}
    ):
        msg = (
            "journeys.sign_in takes (page, user, password), or (page, password) for a sign-in with "
            f"no user name; it takes ({', '.join(p.name for p in params)})"
        )
        raise TypeError(msg)
    return names


def credentials(role: str, names: tuple[str, ...]) -> dict[str, str]:
    """The role's credentials that sign_in takes (`names`), from SMOKE_BROWSER_<ROLE>_USER and
    SMOKE_BROWSER_<ROLE>_PASSWORD. Every one it takes must be set."""
    prefix = f"SMOKE_BROWSER_{role.upper()}"
    wanted = {n: f"{prefix}_{_CREDENTIALS[n]}" for n in names}
    found = {n: os.environ.get(var, "") for n, var in wanted.items()}
    if not all(found.values()):
        msg = (
            f"role {role!r} has no test user: set {' and '.join(wanted.values())} in the "
            "environment (or the git-ignored SMOKE_BROWSER_ENV_FILE), or take it out of "
            f"journeys.ROLES (sign_in takes {', '.join(names)})"
        )
        raise LookupError(msg)
    return found


def gate(status: int, want: str, final_url: str) -> str:
    """Why the page is not the page that was asked for ("" when it is): refused (401/403), or the
    browser ended on any other URL than exactly `want`, the URL the browser itself built from the path
    asked for: another origin, path, slash, query or fragment. A page that legitimately ends elsewhere
    is listed in journeys.SKIP_PAGES with the reason, or by the URL it ends on."""
    if status in (401, 403):
        return f"answered {status}"
    if final_url == want:
        return ""
    if urlsplit(final_url)[:2] != urlsplit(want)[:2]:
        return "moved to another origin"
    if urlsplit(final_url).path == urlsplit(want).path:
        return "changed its own query or fragment"
    return f"moved to {urlsplit(final_url).path or '/'}"


_WANT = "([p, b]) => new URL(p, b).href"
# what json.loads raises on a body that is not JSON, or a JSON value with no `.get`
_NOT_AN_ERROR_BODY = (ValueError, AttributeError)
# pydantic v2, then v1 (FastAPI before 0.100), which says a required list is no list
_MISSING = ("missing", "value_error.missing", "type_error.list")


def missing_query(status: int, body: str) -> tuple[str, ...]:
    """The query parameters a page needs, when its answer is FastAPI's to a request without them:
    422, and every error in `detail` a missing value in the query. Any other answer gives none, so an
    error the page raises itself fails it."""
    if status != 422:
        return ()
    try:
        detail = json.loads(body).get("detail")
    except _NOT_AN_ERROR_BODY:
        return ()
    if not isinstance(detail, list) or not detail:
        return ()
    names: list[str] = []
    for err in detail:
        loc = err.get("loc") if isinstance(err, dict) else None
        if not (
            isinstance(loc, list)
            and len(loc) == 2
            and loc[0] == "query"
            and err.get("type") in _MISSING
        ):
            return ()
        names.append(str(loc[1]))
    return tuple(dict.fromkeys(names))


def _names(subject: str, host: str) -> bool:
    s, h = subject.lower().rstrip("."), host.lower().rstrip(".")
    if s == h:
        return True
    return s.startswith("*.") and "." in h and h.split(".", 1)[1] == s[2:]


def cert_problems(details: object, host: str, now: float) -> list[str]:
    """A pinned certificate must still name the stack's host and be in date."""
    if not isinstance(details, dict):
        return [f"the pinned certificate of {host} could not be read"]
    subject, valid_to = details.get("subjectName"), details.get("validTo")
    out: list[str] = []
    if not isinstance(subject, str) or not _names(subject, host):
        out.append(f"the pinned certificate names {subject!r}, not {host}")
    if not isinstance(valid_to, int | float) or valid_to <= now:
        out.append(f"the pinned certificate of {host} is out of date")
    return out


def axe_problems(raw: object, impacts: frozenset[str]) -> list[str]:
    """axe-core's violations whose impact fails the page, one line each."""
    if not isinstance(raw, list):
        msg = f"axe-core returned {type(raw).__name__}, not its list of violations"
        raise TypeError(msg)
    out: list[str] = []
    for v in raw:
        if not isinstance(v, dict):
            msg = "axe-core returned a violation that is not an object"
            raise TypeError(msg)
        impact = v.get("impact")
        if impact not in impacts:
            continue
        nodes = v.get("nodes")
        count = len(nodes) if isinstance(nodes, list) else 0
        first = ""
        if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict):
            first = f", first {nodes[0].get('target')}"
        out.append(
            f"axe {impact} {v.get('id')}: {v.get('help')} ({count} element(s){first})"
        )
    return out


def _main_frame(request: Request) -> bool:
    """Whether a navigation request is for a page's own document. A tab a link opens asks for it
    before the tab has a frame, and Playwright then raises on `request.frame`."""
    from playwright.sync_api import Error as BrowserError

    try:
        return request.frame.parent_frame is None
    except BrowserError:
        return True


@dataclass
class Watch:
    """What the browser reported, from every page and worker of one context, and every document its
    pages' main frames loaded."""

    seen: list[str] = field(default_factory=list)
    documents: list[tuple[str, int]] = field(default_factory=list)
    # each main-frame document's status and the bytes the server sent (None: unreadable)
    bodies: list[tuple[int, bytes | None]] = field(default_factory=list)

    def attach(self, ctx: BrowserContext) -> None:
        ctx.on("console", self.on_console)
        ctx.on("weberror", self.on_weberror)
        ctx.on("requestfailed", self.on_requestfailed)
        ctx.on("response", self.on_response)
        ctx.expose_binding(_BINDING, self.on_script_error)
        ctx.add_init_script(_ERROR_HOOK)

    def on_script_error(self, source: object, message: object) -> None:
        self.seen.append(f"uncaught exception: {message}")

    def on_console(self, msg: ConsoleMessage) -> None:
        if msg.type in ("error", "assert"):
            self.seen.append(f"console {msg.type}: {msg.text}")

    def on_weberror(self, err: WebError) -> None:
        self.seen.append(f"uncaught exception: {err.error.stack or err.error.message}")

    def on_requestfailed(self, request: Request) -> None:
        self.seen.append(
            f"request failed: {request.method} {request.url} ({request.failure})"
        )

    def on_response(self, response: Response) -> None:
        request = response.request
        if request.is_navigation_request() and _main_frame(request):
            self.documents.append((response.url, response.status))
            from playwright.sync_api import Error as BrowserError

            body: bytes | None = None
            if not 300 <= response.status < 400:  # a redirect has no body
                try:
                    body = response.body()
                except BrowserError:  # gone before it was read: judged unread
                    body = None
            self.bodies.append((response.status, body))
            return  # a page's own document: judged as the page's status
        if response.status >= 400:
            self.seen.append(f"{response.status} {request.method} {response.url}")
            return
        kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if request.resource_type in _NOT_PAGES and kind in _HTML:
            self.seen.append(
                f"{request.resource_type} {response.url} answered {kind}: a fallback page, "
                f"not the {request.resource_type}"
            )

    def clear(self) -> None:
        self.seen.clear()
        self.documents.clear()
        self.bodies.clear()

    def sent_a_document(self) -> str:
        """Why what the server sent for this page's main frame is a whole document ("" when no
        body holds a doctype or an <html>, <head> or <body> start tag); an unread body is not
        known to be a fragment."""
        for status, body in self.bodies:
            if 300 <= status < 400:
                continue
            if body is None:
                return "the body the server sent could not be read, so it is not known to be a fragment"
            m = _DOCUMENT_TAG.search(body.replace(b"\0", b""))
            if m:
                return f"the server sent `{m.group(0).decode('ascii', 'replace')}`"
        return ""

    def late(self) -> list[str]:
        """Each later main-frame document that answered an error."""
        return [
            f"the page's main frame loaded {url}, which answered {status}"
            for url, status in self.documents[1:]
            if status >= 400
        ]

    def problems(self) -> list[str]:
        return list(dict.fromkeys([*self.seen, *self.late()]))


@dataclass(frozen=True)
class Visit:
    """One page as the browser got it."""

    status: int
    html: bool
    gated: str
    problems: list[str]
    landed: str = ""
    needs: tuple[str, ...] = ()


def _settle(page: Page) -> None:
    page.wait_for_load_state("networkidle")
    page.wait_for_function(_HTMX_IDLE)


def _axe(page: Page, impacts: frozenset[str], fragment: bool = False) -> list[str]:
    """axe-core over the whole document in every frame of the page, the main one first. A declared
    fragment's main frame runs without the page-level rules; a frame inside it holds a document of
    its own and runs every rule."""
    script = resources.files("axe_playwright_python").joinpath("axe.min.js")
    source = script.read_text(encoding="utf-8")
    out: list[str] = []
    for frame in page.frames:
        if frame.is_detached():
            continue
        frame.evaluate(source)
        main = frame.parent_frame is None
        where = "" if main else f" (in the frame {frame.url})"
        off = list(PAGE_LEVEL_RULES) if fragment and main else []
        out += [p + where for p in axe_problems(frame.evaluate(_AXE_RUN, off), impacts)]
    return out


def visit(
    page: Page,
    watch: Watch,
    path: str,
    impacts: frozenset[str],
    pinned: bool,
    signed: bool = False,
    fragment: str = "",
) -> Visit:
    """Load `path`, let it settle, judge it, then scroll to its end and watch it for DWELL_SECONDS.
    `fragment` is the reason journeys.FRAGMENTS gives for `path` ("" for a page)."""
    watch.clear()
    want = str(page.evaluate(_WANT, [path, base_url()]))
    response = page.goto(path, wait_until="load")
    if response is None:
        return Visit(0, False, "", [f"{path}: the browser got no response"])
    # a route that needs a query string, answered at exactly the URL asked for with no other document
    # on the way: a page that moves there (a redirect, signed in or out) is judged as a move below
    stayed = len(watch.documents) <= 1 and gate(response.status, want, page.url) == ""
    needs = (
        missing_query(response.status, response.text())
        if stayed and response.status == 422
        else ()
    )
    if needs:
        return Visit(response.status, False, "", [], needs=needs)
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    html = kind in _HTML
    if not html:
        # what the browser made of it: a page sent with no content type, or one it sniffs, it may
        # render as HTML, scripts and all
        shown = str(page.evaluate(_DOCUMENT_TYPE) or "").split(";")[0].strip().lower()
        html = shown in _HTML
    if html:
        _settle(page)
    landed = [
        f"the page's main frame loaded {url}, which answered {status}"
        for url, status in watch.documents[1:]
        if status >= 400
    ]
    if landed:  # a script or meta refresh that lands on an error is the page failing, not moving
        return Visit(response.status, html, "", landed)
    if response.status >= 400 and response.status not in (401, 403):
        # an error is the page failing, never a gate, wherever its error page then sends the browser
        return Visit(
            response.status,
            html,
            "",
            list(
                dict.fromkeys([f"{path} answered {response.status}", *watch.problems()])
            ),
        )
    why = gate(response.status, want, page.url)
    if (
        why
    ):  # what the browser saw on the way out is kept: a signed-in visit is judged on it
        return Visit(
            response.status, html, why, list(dict.fromkeys(watch.problems())), page.url
        )
    problems = [f"{path} answered {response.status}"] if response.status >= 400 else []
    if pinned:
        host = urlsplit(page.url).hostname or ""
        problems += cert_problems(response.security_details(), host, time.time())
    if html:
        sent = watch.sent_a_document() if fragment else ""
        if fragment and (sent or page.evaluate(_WHOLE_DOCUMENT)):
            problems.append(
                f"{path} is declared an HTML fragment in journeys.FRAGMENTS ({fragment}), and it "
                "answers a whole document ("
                + (
                    sent
                    or "the page the browser parsed holds a doctype, or an <html> carrying "
                    "an attribute"
                )
                + "): take it out of journeys.FRAGMENTS, and it is judged as the page it is"
            )
            fragment = ""
        if fragment:
            note = (
                f"{path}: an HTML fragment (journeys.FRAGMENTS: {fragment}), judged without axe's "
                "page-level rules (a lang, a title, landmarks, a first heading, a skip link)"
            )
            if note not in _SUMMARY:
                _SUMMARY.append(note)
        problems += _axe(page, impacts, bool(fragment))
        page.evaluate(_TO_THE_END)
        page.wait_for_timeout(DWELL_SECONDS * 1000)
        _settle(page)
        # what the scroll revealed and what moved during the dwell
        problems += _axe(page, impacts, bool(fragment))
        why = gate(response.status, want, page.url)
        late = [d for d in watch.documents[1:] if d[1] >= 400]
        if (
            why and not late
        ):  # a navigation that lands on an error fails below, not as a move
            # what was judged before the move (axe, the certificate) is kept with it
            return Visit(
                response.status,
                html,
                why,
                list(dict.fromkeys([*problems, *watch.problems()])),
                page.url,
            )
        if not fragment:  # a fragment is judged, but it is no page
            _JUDGED["html"] += 1
    # a document the browser did not take as HTML is judged without the console: what its own viewer
    # logs (an XML tree styled inline, refused by the page's CSP) is the browser's, not the page's;
    # an uncaught exception or a failed request is still the page's
    seen = (
        watch.problems()
        if html
        else [p for p in watch.problems() if not p.startswith("console ")]
    )
    problems = list(dict.fromkeys([*problems, *seen]))
    if (
        not html and not problems and not signed
    ):  # a signed-in answer's type is never said
        _SUMMARY.append(
            f"{path}: {kind or 'no content type'}, not HTML, judged without its console"
        )
    return Visit(response.status, html, "", problems)


def _open(browser: Browser, state: str | None) -> BrowserContext:
    # never ignore_https_errors: a private CA's certificate is pinned (SMOKE_BROWSER_SPKI)
    ctx = browser.new_context(base_url=base_url(), storage_state=state)
    ctx.set_default_timeout(timeout_ms())
    ctx.tracing.start(screenshots=True, snapshots=True)
    return ctx


def _close(ctx: BrowserContext, failed: bool, kind: str) -> None:
    """Keep a failing test's Playwright trace (`page-003.zip`), numbered; the run's output says
    which test each number is. A passing test keeps nothing."""
    path = None
    if failed:
        _EVIDENCE["n"] += 1
        path = out_dir() / f"{kind}-{_EVIDENCE['n']:03d}.zip"
        _SUMMARY.append(f"trace: {path.name}")
    ctx.tracing.stop(path=path)
    ctx.close()


@pytest.fixture(scope="session")
def browser_type_launch_args(
    browser_type_launch_args: dict[str, object],
) -> dict[str, object]:
    """pytest-playwright's launch arguments, plus the certificate pin and the host-resolver map."""
    given = browser_type_launch_args.get("args")
    args = [str(a) for a in given] if isinstance(given, list) else []
    return {**browser_type_launch_args, "args": [*args, *launch_args()]}


class Auth:
    """Each role's signed-in browser state, made once per run (Playwright's storage_state):
    `journeys.sign_in` logs the role's test user in through the real form, waits for a signed-in
    state, and the state is saved and reused. A role whose sign-in failed fails every test that
    needs it, with the same error."""

    def __init__(self, browser: Browser, where: Path) -> None:
        self.browser, self.where = browser, where
        self.states: dict[str, str] = {}
        self.errors: dict[str, BaseException] = {}

    def _make(self, role: str) -> str:
        sign_in: Callable[..., None] = journeys().sign_in
        given = credentials(role, takes(sign_in))
        signed = self.where / f"{role}.json"
        ctx = self.browser.new_context(base_url=base_url())
        ctx.set_default_timeout(timeout_ms())
        try:
            sign_in(ctx.new_page(), **given)
            ctx.storage_state(path=signed)
        finally:
            ctx.close()
        return str(signed)

    def __call__(self, role: str) -> str:
        __tracebackhide__ = True
        if role not in roles():
            msg = f"{role!r} is not in journeys.ROLES {roles()}"
            raise LookupError(msg)
        if role in self.errors:
            raise self.errors[role]
        if role not in self.states:
            try:
                self.states[role] = self._make(role)
            except BaseException as exc:
                self.errors[role] = exc
                raise
        return self.states[role]


@pytest.fixture(scope="session")
def auth_state(browser: Browser, tmp_path_factory: pytest.TempPathFactory) -> Auth:
    return Auth(browser, tmp_path_factory.mktemp("auth"))


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "smoke_page" not in metafunc.fixturenames:
        return
    source = setting("SMOKE_BROWSER_PAGES_FILE")
    if not source:
        msg = (
            "SMOKE_BROWSER_PAGES_FILE is not set: run the suite with make smoke-browser"
        )
        raise ValueError(msg)
    # set in a developer's shell, the variable makes any pytest run here read as the runner: say so
    unset = "unset it in this shell: only make smoke-browser sets it, for its runner"
    if not Path(source).is_file():
        msg = f"SMOKE_BROWSER_PAGES_FILE is set ({source}), but names no file: {unset}"
        raise ValueError(msg)
    if importlib.util.find_spec("pytest_playwright") is None:
        msg = (
            f"SMOKE_BROWSER_PAGES_FILE is set ({source}), so this run is read as the browser-smoke "
            f"runner, but pytest-playwright is not installed here: {unset}"
        )
        raise ValueError(msg)
    skip = skip_pages()
    pages = read_pages(Path(source).read_text(encoding="utf-8"))
    for path in pages:
        if path in skip:
            _SUMMARY.append(f"{path}: not visited ({skip[path]})")
    visited = [p for p in pages if p not in skip]
    if not visited:
        msg = "journeys.SKIP_PAGES leaves out every page, so there is nothing to judge"
        raise ValueError(msg)
    metafunc.parametrize("smoke_page", visited, ids=visited)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed:
        item.stash[_FAILED] = True
    return report


def pytest_collectreport(report: pytest.CollectReport) -> None:
    # a module that skips itself at import (`importorskip`, a module-level skip) runs none of its tests
    if IN_RUNNER and report.skipped:
        _SKIPPED.append(report.nodeid or "(a module)")


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # an xfail (or xpass) hides what the test saw as much as a skip does
    if IN_RUNNER and (
        hasattr(report, "wasxfail")
        or (report.skipped and report.when in ("setup", "call"))
    ):
        _SKIPPED.append(report.nodeid)


def session_problems(pages_ran: bool) -> list[str]:
    """What fails the run as a whole: a skipped or xfailed test, no HTML page judged. Only in the
    runner: the app's own suite, collecting this directory, keeps pytest's own verdicts."""
    if not IN_RUNNER:
        return []
    out = [
        f"{n} was skipped or marked xfail: a test whose result is set aside is not a pass"
        for n in dict.fromkeys(_SKIPPED)
    ]
    if pages_ran and _JUDGED["html"] == 0:
        out.append(
            "no page the browser judged was HTML (each was refused, not HTML, or gated), so "
            "nothing was judged"
        )
    return out


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not IN_RUNNER:
        return
    pages_ran = any(
        "smoke_page" in getattr(i, "fixturenames", ()) for i in session.items
    )
    problems = session_problems(pages_ran)
    _SUMMARY.extend(f"FAIL {p}" for p in problems)
    if problems and exitstatus in (0, pytest.ExitCode.NO_TESTS_COLLECTED):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if _SUMMARY:
        terminalreporter.section("browser smoke")
        for line in _SUMMARY:
            terminalreporter.write_line(line)


def _looker(
    browser: Browser, opened: list[BrowserContext]
) -> Callable[[str, str | None, bool], Visit]:
    impacts = fail_impacts(getattr(journeys(), "AXE_FAIL_IMPACTS", FLOOR))
    pinned = bool(spki_args(setting("SMOKE_BROWSER_SPKI")))
    declared = fragments()

    def look(path: str, state: str | None, signed: bool) -> Visit:
        ctx = _open(browser, state)
        opened.append(ctx)
        watch = Watch()
        watch.attach(ctx)
        return visit(
            ctx.new_page(),
            watch,
            path,
            impacts,
            pinned,
            signed,
            declared.get(path, ""),
        )

    return look


def _needs_note(path: str, needs: tuple[str, ...], who: str) -> str:
    return (
        f"{path}: needs the query parameter(s) {', '.join(needs)}{who} (FastAPI answered 422), so "
        "a visit with no query string is no page and it is not judged: judge it with its query in "
        "a journey"
    )


@pytest.fixture
def judge_page(
    browser: Browser,
    auth_state: Auth,
    request: pytest.FixtureRequest,
) -> Iterator[Callable[[str], None]]:
    """Judge one page: signed out, then signed in as each role in journeys.ROLES."""
    forwards = forwards_signed_in()
    restricted = pages_for()
    opened: list[BrowserContext] = []
    look = _looker(browser, opened)

    def judge(path: str) -> None:
        __tracebackhide__ = True
        anon = look(path, None, False)
        if anon.needs:
            _SUMMARY.append(_needs_note(path, anon.needs, ""))
            return
        problems = list(anon.problems) if not anon.gated else []
        only = restricted.get(path, roles())
        given = f"journeys.PAGES_FOR gives it to {', '.join(only)}"
        if path in restricted and not anon.gated:
            problems.append(f"it opens signed out, and {given}")
        if anon.gated and not roles():
            pytest.fail(
                f"{path} {anon.gated} signed out, and journeys.ROLES declares no role to sign in "
                "as: declare the role that opens it (and write journeys.sign_in), or list it in "
                "journeys.SKIP_PAGES with a reason"
            )
        for role in roles():
            seen = look(path, auth_state(role), True)
            if seen.needs:
                _SUMMARY.append(_needs_note(path, seen.needs, f" signed in as {role}"))
                continue
            if role not in only:  # refused: gated, whatever its refusal page logged
                if not seen.gated:
                    problems.append(
                        f"signed in as {role} it was not refused (status {seen.status}), and {given}"
                    )
                    problems += [f"as {role}: {p}" for p in seen.problems]
                continue
            if anon.gated:
                if seen.gated:
                    problems.append(
                        f"{anon.gated} signed out, and signed in as {role} it {seen.gated}"
                    )
            elif seen.gated and path in forwards and seen.status not in (401, 403):
                _SUMMARY.append(f"{path}: forwards {role} ({forwards[path]})")
                # judged in full where it lands, which may be no page of the list
                there = urlsplit(seen.landed)
                dest = there.path + (f"?{there.query}" if there.query else "")
                if urlsplit(seen.landed)[:2] != urlsplit(base_url())[:2]:
                    problems.append(
                        f"signed in as {role} it forwards to another origin"
                    )
                else:
                    landed = look(dest, auth_state(role), True)
                    if landed.gated:
                        problems.append(
                            f"signed in as {role} it forwards to {there.path}, which {landed.gated}"
                        )
                    problems += [
                        f"as {role}, at {there.path}: {p}" for p in landed.problems
                    ]
            elif seen.gated:
                problems.append(
                    f"a page signed out, and signed in as {role} it {seen.gated} (if it is meant "
                    "to send a signed-in person elsewhere, list it in "
                    "journeys.FORWARDS_SIGNED_IN with the reason)"
                )
            problems += [f"as {role}: {p}" for p in seen.problems]
        if problems:
            pytest.fail("\n".join([f"{path}:", *(f"  {p}" for p in problems)]))

    yield judge
    failed = request.node.stash.get(_FAILED, False)
    for ctx in opened:
        _close(ctx, failed, "page")


def _journey_page(
    browser: Browser, state: str | None, request: pytest.FixtureRequest
) -> Iterator[Page]:
    ctx = _open(browser, state)
    watch = Watch()
    watch.attach(ctx)
    try:
        yield ctx.new_page()
        problems = watch.problems()
        if problems:
            request.node.stash[_FAILED] = True
            pytest.fail("\n".join(["the journey's page reported:", *problems]))
    finally:
        _close(ctx, request.node.stash.get(_FAILED, False), "journey")


@pytest.fixture
def anon_page(browser: Browser, request: pytest.FixtureRequest) -> Iterator[Page]:
    """A signed-out page for a journey; its console errors and failed requests fail the journey."""
    yield from _journey_page(browser, None, request)


@pytest.fixture
def user_page(
    browser: Browser,
    auth_state: Callable[[str], str],
    request: pytest.FixtureRequest,
) -> Iterator[Page]:
    """A page signed in as the first role in journeys.ROLES."""
    if not roles():
        pytest.fail("user_page needs a signed-in role: declare one in journeys.ROLES")
    yield from _journey_page(browser, auth_state(roles()[0]), request)


@pytest.fixture
def page_as(
    browser: Browser,
    auth_state: Callable[[str], str],
    request: pytest.FixtureRequest,
) -> Iterator[Callable[[str], Page]]:
    """`page_as("admin")`: a page signed in as that role, watched like `user_page`."""
    gens: list[Iterator[Page]] = []

    def make(role: str) -> Page:
        gen = _journey_page(browser, auth_state(role), request)
        gens.append(gen)
        return next(gen)

    yield make
    for gen in gens:
        next(gen, None)
