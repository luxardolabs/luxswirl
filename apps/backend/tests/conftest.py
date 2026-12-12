"""Backend test conftest — the test database and the route sweep.

`app.*` and `fixtures.*` import from the run's PYTHONPATH (apps/backend and
apps/backend/tests, set by `make test`).

Tiers are the FLEET's markers, declared by the canonical pytest config, not by
this file:
- `unit`        — no I/O, no DB, no network. Fast, runs in seconds.
- `integration` — crosses a real boundary: the test DB via the `db` fixture
                  (transactional rollback per test), or an ASGI request through
                  the real app. Needs the throwaway DB up (`make test-db-up`).
                  The `db` fixture is registered globally below via
                  `pytest_plugins`, so tests just take a `db` parameter.

Run a single tier:
    pytest -m unit                       # fast feedback loop
    pytest -m integration                # touches the DB or the app
    pytest -m "not integration"          # skip both
"""

from __future__ import annotations

# WHICH DATABASE THIS SUITE TALKS TO — stated here, in the file you open to
# learn how the harness is wired, and checked before a single test is collected.
#
# It is TEST_DATABASE_URL, a dedicated variable, NOT the application's own
# DATABASE__URL. The suite DROPs and recreates the public schema on first use,
# so anyone with DATABASE__URL exported — the ordinary state on a machine that
# also runs the dev stack — used to run the whole suite against the dev database.
# The guard below is the belt: a URL whose database name does not say "test" is
# refused outright rather than dropped.
from fixtures._db_url import TEST_DATABASE_URL

_TEST_DB_NAME = TEST_DATABASE_URL.rsplit("/", 1)[-1]
if "test" not in _TEST_DB_NAME:
    raise RuntimeError(
        f"TEST_DATABASE_URL does not name a throwaway database ({_TEST_DB_NAME!r}). "
        "This harness DROPs and recreates the public schema on first use — "
        "refusing to run."
    )

# Register shared fixtures as a plugin so every test gets them by name. Without
# this, each test file does `from fixtures.db import db`, which the test method's
# own `db` parameter then shadows — tripping ruff F811 ~147× across the suite.
pytest_plugins = [
    "fixtures.db",
    "fixtures.committed_db",
    "fixtures.encryption",
    "fixtures.logs",
    "fixtures.notification_providers",
]


# No `pytest_configure` registering markers here. The canonical pytest config
# declares the fleet's vocabulary — unit / integration / db / slow — and this
# suite now uses it: `pure` became `unit` and `api` became `integration` (an
# ASGI request through the real app crosses a real boundary, which is what
# `integration` means).
#
# Registering them here was also unsafe for a second reason: the route-smoke
# asserter below defines its own `pytest_configure`, and two definitions in one
# module means the later one silently wins. From asserter v18 that shadowed this
# one, so every marker went unregistered and `--strict-markers` failed 12 files
# at collection.


# ═══════════════════════════════════════════════════════════════════════════
# luxarch route-smoke asserter — pasted here rather than imported as a plugin
# because pytest only auto-loads conftest.py, and a guard cannot prove a
# pytest_plugins entry resolves. It records every route the suite requests and
# fails the session on any registered route nothing reached.
# ═══════════════════════════════════════════════════════════════════════════

# luxarch:route-smoke asserter v24 — DO NOT edit the marker line above (fw.route_smoke_wired finds it).
#
# WHY THIS FILE EXISTS
# A dependency deprecates an API; your code keeps working (warning only); a later pin makes it RAISE;
# `poetry.lock` bumps — and the code is now broken with nothing failing. Not audit (a deprecation is
# not a CVE), not mypy (the attribute still exists; the behaviour changed), not the lock diff. It bit
# one repo twice in six weeks (Starlette TemplateResponse arg order; pydantic `model_fields` instance
# access), both caught by luck. The canonical pytest config already has `filterwarnings = error` — the
# exact mechanism that turns a DeprecationWarning into a failing test one version EARLY. It was inert
# because no test executed the line. The surfaces where deprecations bite hardest (admin pages, error
# handlers, exports) are the least covered. So the fix is not a warning filter — it is: EVERY registered
# route is exercised by the suite, so `filterwarnings = error` actually fires everywhere it matters.
#
# WHAT THIS DOES
# Records every route the suite hits (via a Starlette-level patch — client/app-agnostic) and, at the
# end of the session, fails if any registered HTTP/WebSocket route was never requested. Binary and
# un-gameable: it is the FACT (the route ran), not line-coverage %, not a static guess.
#
# HOW TO WIRE IT (see: luxarch --playbook route-smoke)
#   1) Save this as tests/conftest.py, or paste its body into your existing tests/conftest.py.
#   2) Set APP_IMPORT below to your app factory / instance import.
#   3) Keep `filterwarnings = error` in your pytest config (canonical). Route-smoke + that pairing is
#      what catches the deprecation BEFORE the pin that makes it fatal — either alone is insufficient.
#   4) Cover the hard routes for real: log in through the REAL login route (never forge a cookie or
#      override the auth dependency); assert a route was REQUESTED, not a response shape (fragment
#      endpoints legitimately return bare HTML); reset the rate-limit counter, don't disable the limiter.
#      For the canonical PATTERNS as a fill-in scaffold, run `luxarch --emit route-smoke-example` — the
#      technique is versioned in the image so you copy it, never a drifting other-repo's tests.
#   5) Exempt only what genuinely has no test surface (health/metrics) — with a comment saying why.
#
# NOTE FOR ADOPTERS AND FOR WHOEVER EDITS THIS ASSET NEXT: this block carries NO module-level imports,
# deliberately. It is pasted BELOW existing code in an existing tests/conftest.py, where
# `from __future__ import …` is a SyntaxError (it must be the first statement) and any other import is
# ruff E402 — and luxlint's emitted-asset exemption drops T201/T203/PLC0415, NOT E402. So an import
# here leaves an adopter choosing between editing a DO-NOT-EDIT block and carrying a permanent red.
# v9 had none; v11 added two and cost an adopter exactly that. Import inside a function if
# you ever need one — PLC0415's exemption already covers that.

# --- EDIT THIS: how your app object is imported (the thing that owns the route table). ---
APP_IMPORT = "app.main:app"  # "package.module:attribute"

# --- EDIT THIS: routes a test DELIBERATELY drives to a 5xx (error-handler coverage). Each needs a
# why. Anything not listed here that returns 5xx during the suite is a real bug and fails the run. ---
EXPECT_5XX: frozenset[str] = frozenset(
    {
        # "/__error__",  # exercises the 500 handler on purpose
        # Readiness answers 503 while the database does not answer: the container
        # healthcheck's signal. tests/api/test_api_smoke.py drives it there on purpose.
        "/health/ready",
    }
)

# --- EDIT THIS: GET routes that ALWAYS redirect by design, and that the suite therefore only ever
# sees as a 3xx. Each needs a why. Ships EMPTY. LUXMOMENTU-76: a suite logged its session-scoped
# client out in one test file, and because `test_route_smoke.py` sorts after it, ALL 46 authenticated
# routes were requested logged out. Each returned 307 to the login page, each satisfied
# `status_code < 500`, and the suite proved the login redirect worked and nothing else. A genuine 500
# — a template reading a context key the handler never set — passed 417 tests.
#
# The bar was "the route RAN", and an auth bounce means the HANDLER never ran: only the middleware
# did. So a GET route the suite never saw produce a non-3xx has not been covered, whatever `_HIT`
# says. Scoped to GET because a POST/PUT/DELETE that always redirects is post-redirect-get and
# correct — excluding those by STRUCTURE rather than by allowlist is what keeps this list short.
#
# Note the shape of the escape: the LUXMOMENTU case would have needed 46 entries here. One line is a
# considered exception; forty-six is a confession.
EXPECT_3XX: frozenset[str] = frozenset(
    {
        # Reviewed, not inherited. Both redirect UNCONDITIONALLY — there is no
        # state in which either renders a template, so there is nothing for the
        # sweep to exercise inside them.
        "/",  # the root has no page of its own; it always sends you to /dashboard
        "/logout",  # its whole job is to clear the cookie and send you to /login;
        # test_logout_ends_the_session asserts that on its own session
    }
)

# --- EDIT THIS: routes with no meaningful test surface. Keep it short; each needs a why. ---
# Ships EMPTY, with the common cases commented — like EXPECT_5XX above. It used to ship `/health`
# and `/metrics` LIVE as "examples", and that is what caused LUXMOMENTU-61: a repo inherited an
# exemption for `/metrics`, the route was never registered (`get_metrics()` had no caller, so the
# Prometheus registry could never be scraped), and the pre-written comment — "prometheus scrape — no
# behaviour to assert" — made an absence that nobody had reviewed read as a decision somebody had.
# An exemption you did not write is the most expensive kind: it survives onboarding and a full
# burn-down because it looks considered. Uncomment only what this app actually serves.
EXEMPT: frozenset[str] = frozenset(
    {
        # Both verified SERVED, not inherited: curled through real uvicorn on the
        # built image — /health returns the status/version/environment JSON and
        # /metrics returns 200 with the Prometheus exposition. v16 ships these
        # commented because a repo once inherited a /metrics exemption for a
        # route that was never registered at all.
        "/health",  # liveness probe — the container healthcheck exercises it
        "/metrics",  # prometheus scrape — tests/api asserts the exposition itself
    }
)

# ── recording (do not edit below) ──────────────────────────────────────────────────────────────
_HIT: set[int] = (
    set()
)  # ids of route objects that were exercised (see _patch_route_class)
_OUTCOMES = {"passed": 0, "failed": 0, "skipped": 0}
# route id -> the 5xx statuses the suite saw from it. --playbook route-smoke line 84
# claims route-smoke "catches ordinary logic bugs that 500 on first request", but nothing recorded
# status, so that sentence was only true when a test author happened to assert on it. Four prod
# 500s shipped while this asserter reported PASS. Recording status is NOT a response-SHAPE
# assertion — a bare-HTML fragment still passes; only a 5xx fails.
_SERVER_ERRORS: dict[int, set[int]] = {}
# route id -> the (status, location-path) pairs the suite saw, and the set of routes that produced at
# least one NON-redirect response. Together these answer "did the handler ever actually run?", which
# `_HIT` cannot: a 307 from auth middleware records a hit for a handler that never executed
# (the logged-out suite above). A 4xx counts as rendered — an explicit refusal is the route answering, where a
# silent bounce to a login page is not.
_REDIRECTS: dict[int, set[tuple[int, str]]] = {}
_RENDERED: set[int] = set()
# Under `pytest -n` (xdist) every worker is its own process with its own recorder, and the CONTROLLER,
# where pytest_sessionfinish certifies, runs no test at all: it saw 0 requests and refused a green run
# outright. Route ids differ per process, so each worker translates its ids to (host, method,
# path) before handing them back, and the controller maps them onto its own ids.
_WORKER_PAYLOADS: list[dict[str, list[object]]] = []


# The functions that pytest or Starlette call with their own objects are defined inside a factory
# that imports those libraries' types (this block may only import inside a function, see the NOTE
# above), so each carries its real signature with no suppression. The module-level names are what
# the factory returns.
def _recorder() -> object:
    # CRITICAL: FastAPI's APIRoute OVERRIDES both handle() and matches() (subclass wins), and FastAPI
    # dispatches by calling `original_route.handle(...)` on the APIRoute directly — so patching only
    # the Starlette parent Route recorded ZERO hits (v1 patched handle, v2 added matches; both missed).
    # Patch APIRoute FIRST, then the Starlette Route (WebSocketRoute etc. still go through Route). The
    # `Match.FULL` enum is shared. (Root-caused, and the fix confirmed live in an adopting repo.)
    import json

    import starlette.routing as _r
    from starlette.types import Message, Receive, Scope, Send

    def _patch_route_class(cls: type[_r.BaseRoute], match_full: _r.Match) -> None:
        # Record the route OBJECT'S IDENTITY, not (method, path). The recorder only ever sees `self`, which
        # knows its UNPREFIXED path, while the mount prefix lives on the parent wrapper — so a string key
        # could never agree between recording and enumeration (they'd both have to reconstruct the full
        # path, and the recorder can't). Keying on `id(route)` makes the two sides agree BY CONSTRUCTION:
        # enumeration walks the same objects and records their ids. (Proven end-to-end on a real repo.)
        # Record on BOTH matches() (fires on a FULL match even if a dep later 403s — import-time deprecations
        # still caught) and handle() (body dispatch). Idempotent per class (`_PATCHED` holds the
        # functions this block installed); `_HIT` is a set so a super() double-record is harmless.
        if cls.handle in _PATCHED:
            return
        _orig_matches = cls.matches

        def matches(self: _r.BaseRoute, scope: Scope) -> tuple[_r.Match, Scope]:
            result = _orig_matches(self, scope)
            try:
                if result[0] == match_full:
                    _HIT.add(id(self))
            except Exception:
                pass
            return result

        _orig_handle = cls.handle

        async def handle(
            self: _r.BaseRoute, scope: Scope, receive: Receive, send: Send
        ) -> None:
            _HIT.add(id(self))

            async def _send(message: Message) -> None:
                # `http.response.start` carries the status. Wrapped rather than inspected after the fact
                # so it works for any client and for streaming responses alike.
                try:
                    if message.get("type") == "http.response.start":
                        status = int(message.get("status", 0))
                        if status >= 500:
                            _SERVER_ERRORS.setdefault(id(self), set()).add(status)
                        headers: dict[bytes, str] = {}
                        for k, v in message.get("headers") or ():
                            # The first of a repeated header, as a client reads `Location`.
                            headers.setdefault(
                                k.lower(), v.decode("latin-1", "replace")
                            )
                        # An htmx request is bounced with 200 + `HX-Redirect` (or `HX-Location`), because
                        # htmx would follow a 3xx inside its XHR and swap the target page into the
                        # fragment. The handler did not render either way, so both are redirects.
                        hx = headers.get(b"hx-redirect") or headers.get(b"hx-location")
                        if 300 <= status < 400 or (hx and status < 400):
                            loc = hx or headers.get(b"location", "")
                            if loc.lstrip().startswith("{"):
                                # HX-Location's JSON form: {"path": "/login", "target": ...}
                                try:
                                    parsed = json.loads(loc)
                                except ValueError:
                                    parsed = None
                                if isinstance(parsed, dict):
                                    loc = str(parsed.get("path", ""))
                            # Query string dropped: `?next=/admin/users` differs per route and would
                            # hide that a dozen routes all bounce to the SAME page.
                            _REDIRECTS.setdefault(id(self), set()).add(
                                (status, loc.split("?")[0])
                            )
                        else:
                            _RENDERED.add(id(self))
                except Exception:
                    pass
                await send(message)

            await _orig_handle(self, scope, receive, _send)

        _PATCHED.update((matches, handle))
        for name, fn in (("matches", matches), ("handle", handle)):
            setattr(cls, name, fn)

    _patch_route_class(_r.Route, _r.Match.FULL)
    try:
        import fastapi.routing as _fr

        _patch_route_class(_fr.APIRoute, _r.Match.FULL)
    except (
        Exception
    ):  # no FastAPI (shouldn't happen for a fastapi-web repo) — Route patch stands
        pass
    return _patch_route_class


# The functions this block installed on Starlette's route classes: a class whose `handle` is one of
# them is already patched.
_PATCHED: set[object] = set()
_patch_route_class = _recorder()


def _registered_route_entries() -> list[tuple[str, str, str, int]]:
    # (HOST, method, FULL prefixed path, id(route)). The id is what matching keys on (agrees with the
    # recorder by construction). The HOST is carried down so shadow-detection keys on (host, method,
    # path): a Host()-composed app reaches the SAME route object once per hostname, and different
    # sub-apps legitimately share `/`, `/docs`, … — neither is a shadow, because Starlette matches
    # exactly ONE host per request (the v8 false positive). The prefix is NOT on the route —
    # it's on the wrapper: `_IncludedRouter.include_context.prefix` (empty on `.original_router.prefix`)
    # and `Mount.path`.
    mod, _, attr = APP_IMPORT.partition(":")
    import importlib
    from collections.abc import Iterable

    app = getattr(importlib.import_module(mod), attr or "app")
    entries: list[tuple[str, str, str, int]] = []
    _UNDESCENDED.clear()

    # The walk reads each route by what it carries, not by its class: Starlette's wrappers differ
    # across versions, so a route is any object here.
    def _walk(routes: Iterable[object], prefix: str = "", host: str = "") -> None:
        for route in routes:
            # Starlette >=1.x wraps include_router() results instead of flattening — the real routes hang
            # off `.original_router.routes`, and the include prefix lives on the wrapper's include_context.
            inner = getattr(route, "original_router", None)
            if inner is not None:
                ictx = getattr(route, "include_context", None)
                _walk(inner.routes, prefix + (getattr(ictx, "prefix", "") or ""), host)
                continue
            sub = getattr(route, "routes", None)
            kind = type(route).__name__
            if kind == "Mount":  # a Mount (sub-app) carries its prefix on `.path`
                mpath = prefix + (getattr(route, "path", "") or "")
                # Record the mount's OWN path with a sentinel method. A Mount has no `.methods` and a
                # bare ASGI sub-app (`app.mount("/metrics", make_asgi_app())`) has no `.routes`
                # either, so it used to vanish from the walk entirely — invisible to BOTH halves:
                # never reportable as uncovered, and, once v13 added the inverse check, never
                # exemptable either, because the exemption read as stale. The one surface this
                # asserter cannot check was also the one it refused to let you document, and the
                # message said "describing a route that does not exist" about a route that was
                # serving 200s.
                #
                # The sentinel keeps it out of the COVERAGE requirement — a third-party ASGI app's
                # internals are not this asserter's business — while making it visible to the stale
                # check.
                entries.append((host, "MOUNT", mpath, id(route)))
                if sub:
                    _walk(sub, mpath, host)
                continue
            if (
                sub is not None and kind == "Host"
            ):  # discriminates on HOSTNAME → no path prefix, new host
                _walk(
                    sub,
                    prefix,
                    getattr(route, "host", "") or getattr(route, "path", "") or host,
                )
                continue
            path = prefix + getattr(route, "path", "")
            methods = getattr(route, "methods", None)
            if methods:  # APIRoute / Route
                for m in set(methods) - {"HEAD", "OPTIONS"}:
                    entries.append((host, m, path, id(route)))
            elif type(route).__name__ == "WebSocketRoute":
                entries.append(
                    (
                        host,
                        "WS",
                        prefix
                        + str(
                            getattr(route, "path_format", None)
                            or getattr(route, "path", "")
                            or ""
                        ),
                        id(route),
                    )
                )
            elif _holds_routes(route):
                # A node that is no route the walk reads, yet carries routes of its own (or holds an
                # object that does): a container this walk does not descend, so every route under it
                # is invisible to coverage. That is the mis-walk, whatever the route count.
                _UNDESCENDED.append(f"{kind} at {path or '/'!r}")

    _walk(app.routes)
    return entries


# The route-table nodes the last walk met and could not descend (see `_holds_routes`). A walk that
# leaves any behind is mis-walking the table (a Starlette wrapper it does not know), so the run
# certifies nothing. A small app whose every node is read is judged on its routes like any other.
_UNDESCENDED: list[str] = []


def _routes_of(obj: object) -> list[object]:
    try:
        routes = getattr(obj, "routes", None)
    except Exception:  # a property that raises holds nothing this walk can read
        return []
    return list(routes) if isinstance(routes, (list, tuple)) else []


def _holds_routes(node: object) -> bool:
    # True when the node carries a non-empty `.routes`, or holds (as any attribute) an object that
    # does: the shape of every router wrapper, whatever its class or attribute is called.
    if _routes_of(node):
        return True
    try:
        held = list(vars(node).values())
    except TypeError:  # no __dict__ (slots): only its `.routes`, read above
        return False
    return any(_routes_of(v) for v in held if v is not node)


def _by_rid(
    entries: list[tuple[str, str, str, int]],
) -> dict[int, list[tuple[str, str, str]]]:
    out: dict[int, list[tuple[str, str, str]]] = {}
    for h, m, p, rid in entries:
        out.setdefault(rid, []).append((h, m, p))
    return out


def _worker_payload(
    entries: list[tuple[str, str, str, int]],
) -> dict[str, list[object]]:
    """This worker's recordings, keyed by (host, method, path) so another process can read them."""
    by_rid = _by_rid(entries)

    def keyed(rids: set[int]) -> list[tuple[str, str, str]]:
        return sorted({k for r in rids for k in by_rid.get(r, ())})

    return {
        "hit": [list(k) for k in keyed(_HIT)],
        "rendered": [list(k) for k in keyed(_RENDERED)],
        "server_errors": [
            [list(k), sorted(v)]
            for r, v in _SERVER_ERRORS.items()
            for k in by_rid.get(r, ())
        ],
        "redirects": [
            [list(k), [list(x) for x in sorted(v)]]
            for r, v in _REDIRECTS.items()
            for k in by_rid.get(r, ())
        ],
    }


def _route_key(o: object) -> tuple[str, ...] | None:
    return tuple(str(x) for x in o) if isinstance(o, list) else None


def _merge_worker_payloads(entries: list[tuple[str, str, str, int]]) -> None:
    rid_by_key: dict[tuple[str, ...], int] = {
        (h, m, p): rid for h, m, p, rid in entries
    }

    def rid_of(o: object) -> int | None:
        key = _route_key(o)
        return rid_by_key.get(key) if key is not None else None

    for payload in _WORKER_PAYLOADS:
        for k in payload.get("hit", []):
            if (rid := rid_of(k)) is not None:
                _HIT.add(rid)
        for k in payload.get("rendered", []):
            if (rid := rid_of(k)) is not None:
                _RENDERED.add(rid)
        for item in payload.get("server_errors", []):
            if (
                isinstance(item, list)
                and len(item) == 2
                and isinstance(item[1], list)
                and (rid := rid_of(item[0])) is not None
            ):
                _SERVER_ERRORS.setdefault(rid, set()).update(
                    int(str(st)) for st in item[1]
                )
        for item in payload.get("redirects", []):
            if (
                isinstance(item, list)
                and len(item) == 2
                and isinstance(item[1], list)
                and (rid := rid_of(item[0])) is not None
            ):
                _REDIRECTS.setdefault(rid, set()).update(
                    (int(str(x[0])), str(x[1]))
                    for x in item[1]
                    if isinstance(x, list) and len(x) == 2
                )


def _pytest_hooks() -> tuple[object, object, object, object]:
    # The hooks need `pytest` for their types and the xdist decorator, and this block may only import
    # inside a function (see the NOTE above), so they are built here and bound below.
    # v19: bound below rather than registered from a `pytest_configure`. v18 defined
    # `pytest_configure`, and this block is pasted into the repo's own conftest, where Python keeps
    # only the LAST def of a name: it silently replaced the repo's hook (one repo lost three
    # dynamically registered markers, 12 files failed collection under --strict-markers).
    # This block defines no hook name a repo's conftest would also define.
    import sys

    import pytest

    def pytest_runtest_logreport(report: pytest.TestReport) -> None:
        # Count outcomes so the 0-hits net can tell "the request suite SKIPPED (e.g. a DB-less run)" from
        # "tests ran but the recorder saw nothing (real misconfig)". A real skip is decided
        # at SETUP. CRITICAL: an xfail RAN — pytest reports it at the CALL phase with outcome=="skipped" and
        # `wasxfail` set, so it must NOT be counted as a skip, or a single xfail (the fleet's own
        # known-broken idiom) would disarm net #2 and route-smoke would certify nothing.
        if report.when == "setup" and report.outcome == "skipped":
            _OUTCOMES["skipped"] += 1
        elif report.when == "call":
            outcome: str = report.outcome
            if outcome == "skipped" and getattr(report, "wasxfail", False):
                outcome = "xfailed"  # an xfail executed; it is not a skip
            _OUTCOMES[outcome] = _OUTCOMES.get(outcome, 0) + 1

    # The controller collects each worker's payload as the worker goes down. `pytest_testnodedown` is
    # xdist's own hook, so it is marked `optionalhook=True` (inert without xdist).
    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(node: object, error: object) -> None:
        payload = getattr(node, "workeroutput", {}).get("luxarch_route_smoke")
        if payload:
            _WORKER_PAYLOADS.append(payload)

    def _say(session: pytest.Session, text: str) -> None:
        # Through pytest's terminal reporter, as pytest prints its own summary; on stderr when the
        # reporter is switched off (`-p no:terminal`). Never print(): the adopter's lint refuses it.
        manager = getattr(getattr(session, "config", None), "pluginmanager", None)
        reporter = (
            manager.get_plugin("terminalreporter") if manager is not None else None
        )
        if reporter is not None:
            reporter.write_line(text)
        else:
            sys.stderr.write(text + "\n")

    def _session_is_narrowed(session: pytest.Session) -> bool:
        """True when this run deliberately selected a SUBSET of the suite.

        Net #2 exists to catch a blind RECORDER on a run where request tests ran and
        recorded nothing. A focused run (`pytest tests/unit/x.py`, `-k`, a node id) selects no request
        tests at all, so zero hits is the correct outcome — not evidence of misconfiguration. The only
        stand-down signal was the skip count, and a narrowed selection has 0 skips, so every focused
        unit-test run "failed". That is the everyday TDD loop, and a red exit there trains people to
        ignore the exit code, which blunts the loud-fail nets that actually matter.

        Certification requires the WHOLE configured suite; anything narrower says so and stands down."""
        # If narrowing cannot be determined, answer NOT narrowed so every loud-fail net still fires. The
        # opposite default would let an unrecognised session shape stand the asserter down silently —
        # a hollow green, which is the failure this whole file exists to prevent.
        opt = getattr(getattr(session, "config", None), "option", None)
        if opt is None:
            return False
        if getattr(opt, "keyword", "") or getattr(opt, "markexpr", ""):
            return True  # -k / -m
        if getattr(session, "deselected", 0):
            return True
        try:
            testpaths = list(session.config.getini("testpaths") or [])
        except Exception:
            testpaths = []
        try:
            args = [a for a in (session.config.args or []) if not a.startswith("-")]
        except Exception:
            return False
        if not args:
            return False  # bare `pytest` with testpaths from config — the full suite
        # Explicit args that are not exactly the configured testpaths = a deliberate subset. A node id
        # (`file::test`) is always narrower than a path.
        if any("::" in a for a in args):
            return True
        import os.path

        # The string comparison below once reported EVERY run as narrowed under the fleet's own
        # canonical config, so route-smoke certified nothing on any repo using it — while
        # fw.route_smoke_wired stayed green and the stand-down message read like normal operation ("run
        # the full suite to certify", when the full suite is what ran). The reporter's probe on a real
        # `make test`:
        #
        #     rootdir /   inifile /pytest.ini   testpaths ['tests']   args ['/w']   deselected 0
        #
        # `luxlint --emit-config pytest` ships `testpaths = tests`, and the fleet pattern mounts that
        # file read-only and runs `pytest -c /pytest.ini` with the repo at the work dir. rootdir becomes
        # `/`, so `testpaths` cannot resolve against it and pytest falls back to collecting from the cwd,
        # setting args to the work dir. Collection is complete; only the comparison breaks. Two guards
        # disagreeing about the same prescribed setup, with the asserter the one that lost.
        #
        # So: pytest's own fallback is not a deliberate subset.
        root = os.path.normpath(str(getattr(session.config, "rootpath", "") or ""))
        here = os.path.normpath(os.getcwd())
        if len(args) == 1 and os.path.normpath(args[0]).rstrip("/") in {root, here}:
            return False
        # v16 also had an "ini file outside the rootdir -> not narrowed" leg here. It is GONE, because it
        # was redundant AND harmful. Redundant: the rootdir/cwd check above already handles
        # every case the narrowed-run report raised — verified against the reporter's probe. Harmful: it returned
        # not-narrowed OUTRIGHT, discarding the args, so `pytest -c /cfg/pytest.ini --rootdir=/app
        # tests/test_tool_gate.py` read as the full suite, recorded zero route hits and the zero-hits net
        # REFUSED. That is the focused-run failure — the everyday focused run goes red — coming back
        # through a new leg. The comment beside it said it should only skip the testpaths COMPARISON; the
        # code switched off the whole determination. Correct intent, broader implementation.
        #
        # Deleted rather than reordered: with the rootdir/cwd check present it has no remaining job, and a
        # leg that does nothing is one someone later has to work out the purpose of.
        #
        # Args are compared BOTH as written and relative to the cwd/rootdir, so `pytest /app/tests` with
        # `testpaths = tests` is recognised as the full suite rather than standing the asserter down —
        # a stand-down is a hollow green, and the absolute spelling of a configured testpath is not a
        # deliberate subset.
        want = {os.path.normpath(t).rstrip("/") for t in testpaths}
        got: set[str] = set()
        for a in args:
            n = os.path.normpath(a).rstrip("/")
            got.add(n)
            for base in (here, root):
                if base and n.startswith(base.rstrip("/") + os.sep):
                    got.add(n[len(base.rstrip("/")) + 1 :])
        if not want:
            # No testpaths to compare against: an explicit FILE is the only thing that still reads as a
            # deliberate subset. A directory arg with no configured testpaths could be the whole suite.
            return any(a.endswith(".py") for a in args)
        # COVERAGE, not intersection. `pytest tests` under `testpaths = ["tests", "integration"]` runs half
        # the suite, and an intersection test would call that the full one — a stand-down, which is a
        # hollow green. Every configured testpath must be named for this to be the whole suite.
        return not want <= got

    def pytest_sessionfinish(
        session: pytest.Session, exitstatus: int | pytest.ExitCode
    ) -> None:
        # Only CERTIFY on a green run — a red suite's route list is untrustworthy (a failed test may have
        # aborted before its route ran). But say so OUT LOUD: a silent skip lets coverage lapse invisibly
        # while the suite is red. Non-enforcing by design; just visible.
        if exitstatus not in (0, None):
            _say(
                session,
                "\nluxarch route-smoke: INERT — suite exitstatus="
                f"{exitstatus}, route certification SKIPPED. NO route is certified until the failing "
                "test(s) are fixed. See luxarch --playbook route-smoke.",
            )
            return
        workeroutput = getattr(getattr(session, "config", None), "workeroutput", None)
        try:
            entries = _registered_route_entries()
        except (
            Exception
        ) as exc:  # app import misconfigured — make it loud, not silently green
            refusal = (
                f"luxarch route-smoke: could not import the app via APP_IMPORT={APP_IMPORT!r} "
                f"({exc}). Set it to your app factory/instance. See luxarch --playbook route-smoke."
            )
            if isinstance(workeroutput, dict):
                # An xdist WORKER hands the refusal to the controller as its `shouldfail`, which the
                # controller stops on: a worker whose session-finish hook raises reports nothing.
                workeroutput["shouldfail"] = refusal
                _say(session, refusal)
                return
            raise SystemExit(refusal) from exc
        if workeroutput is not None:
            # An xdist WORKER: hand the recordings to the controller and certify nothing here. Each worker
            # saw only its share of the suite, so a per-worker verdict would be wrong in both directions.
            workeroutput["luxarch_route_smoke"] = _worker_payload(entries)
            return
        _merge_worker_payloads(entries)
        # Loud-fail net #3: a duplicate (HOST, method, path) — from DISTINCT route objects — means the app
        # registered the same method+path twice under one host, so one handler shadows the other (the
        # shadowed one is dead/unreachable). Keyed on HOST because a Host()-composed app reaches the same
        # route under N hostnames and different sub-apps share `/`, `/docs`, … — those are not shadows
        # (Starlette matches exactly one host per request), so keying on (method, path) alone false-flagged
        # thousands (v8). A collision is real only when two DIFFERENT route ids share it.
        seen: dict[tuple[str, str, str], int] = {}
        shadowed: set[tuple[str, str, str]] = set()
        for h, m, p, rid in entries:
            k = (h, m, p)
            if k in seen and seen[k] != rid:
                shadowed.add(k)
            else:
                seen.setdefault(k, rid)
        if shadowed:
            dupes = sorted(
                f"{m} {p}" + (f" @{h}" if h else "") for (h, m, p) in shadowed
            )
            raise SystemExit(
                f"luxarch route-smoke: {len(shadowed)} (host, method, path) registered by more than one "
                f"handler — one SHADOWS the other (the shadowed one is dead/unreachable). Remove the dead "
                f"handler. Duplicates: {dupes}. See --playbook route-smoke."
            )
        # Loud-fail net #1: ZERO routes, or a route-table node the walk could not descend → the
        # enumerator is mis-walking, so a verdict on what it did read would be a hollow green.
        if not entries:
            raise SystemExit(
                "luxarch route-smoke: enumerated 0 routes — the walk found NOTHING, so this run certifies "
                "nothing (a hollow green). Either APP_IMPORT is wrong, or the app composes its routes in a "
                "container the walker doesn't descend (a Host()/Mount sub-app, an unusual router wrapper). "
                "Refusing to certify. Re-emit the asserter (luxarch --emit route-smoke) and check APP_IMPORT. "
                "See --playbook route-smoke."
            )
        if _UNDESCENDED:
            raise SystemExit(
                f"luxarch route-smoke: the route table holds {len(_UNDESCENDED)} node(s) that carry routes "
                f"this walk does not descend ({sorted(_UNDESCENDED)}), so the routes under them are "
                "invisible to coverage: the asserter is mis-walking the route table (Starlette version?). "
                "Refusing to certify — a verdict on the rest would be a hollow green. Update the asserter "
                "(luxarch --emit route-smoke). See --playbook route-smoke."
            )
        # Loud-fail net #2: routes exist but NOTHING was recorded. Two cases, cleanly separable by the skip
        # count: if the request suite SKIPPED (a DB-less `make test` → 0 hits / many skipped),
        # route-smoke simply wasn't exercised this run — that's NOT a misconfiguration; stand down (the
        # DB-full run enforces coverage). Only when tests actually RAN and still recorded nothing is the
        # recorder blind (wrong app / bypassing TestClient) — THAT is the misconfig to fail on.
        if entries and not _HIT:
            if _session_is_narrowed(session):
                _say(
                    session,
                    "luxarch route-smoke: not evaluated — this run selected a SUBSET of the suite, which "
                    "need not contain any route test. Certification requires the full suite.",
                )
                return
            if _OUTCOMES["skipped"]:
                _say(
                    session,
                    f"luxarch route-smoke: not evaluated — 0 requests observed but {_OUTCOMES['skipped']} "
                    "test(s) skipped, so the request suite didn't run this pass (DB-less?). The DB-full run "
                    "enforces coverage.",
                )
                return
            raise SystemExit(
                "luxarch route-smoke: 0 requests were observed across the whole suite while "
                f"{len(entries)} routes are registered and nothing skipped. TWO causes look identical from "
                "zero hits: (a) the recorder isn't observing — wrong APP_IMPORT, or a TestClient that "
                "bypasses the app (e.g. Starlette 1.x needs httpx2 installed, or the test network has no DNS "
                "for db/redis so every request dies before routing); or (b) the suite has NO route tests "
                "yet. Make ONE real request — a single public-page GET — to disambiguate: if it records, "
                "it's (b), you have real coverage gaps to fill (KEEP that probe, it's load-bearing — remove "
                "the last route test and this refusal returns). If it still doesn't record, it's (a), fix "
                "the wiring. Under `pytest -n` the workers' recordings are merged here (asserter v18+); an "
                "OLDER asserter under xdist shows exactly this message on a healthy suite, so re-emit it "
                "(luxarch --emit route-smoke) before hunting (a). Refusing to certify on zero requests "
                "either way. See --playbook route-smoke."
            )
        # Loud-fail net #4: a route the suite REQUESTED returned 5xx. `--playbook
        # route-smoke` line 84 claims route-smoke "catches ordinary logic bugs that 500 on first request",
        # but nothing looked at status, so the claim held only where a test author happened to assert on
        # it. A test that requests POST /vendors and gets a 500 satisfied the old asserter completely;
        # four such 500s shipped to production while this file reported PASS.
        #
        # This is NOT the response-SHAPE assertion the playbook warns against — a fragment endpoint
        # returning bare HTML still passes. Only a 5xx fails, and EXPECT_5XX exempts a route a test drives
        # to an error on purpose.
        if _SERVER_ERRORS:
            by_rid = {rid: (m, p_) for (_h, m, p_, rid) in entries}
            bad = sorted(
                f"{by_rid[rid][0]:4} {by_rid[rid][1]}  -> {sorted(codes)}"
                for rid, codes in _SERVER_ERRORS.items()
                if rid in by_rid and by_rid[rid][1] not in EXPECT_5XX
            )
            if bad:
                session.exitstatus = 1
                raise SystemExit(
                    f"luxarch route-smoke: {len(bad)} route(s) returned 5xx to the suite. The request was "
                    "recorded, so route coverage looks satisfied — but the route is BROKEN. Fix it, or if "
                    "a test drives it to an error deliberately, add the path to EXPECT_5XX with a reason:"
                    "\n  " + "\n  ".join(bad) + "\nSee luxarch --playbook route-smoke."
                )
        # Loud-fail net #5: every response a GET route gave the suite was a REDIRECT.
        # `_HIT` records that the route MATCHED, which an auth bounce satisfies — the middleware ran and
        # the handler did not. A reporting repo logged its session-scoped client out in one test file, and
        # because the smoke file sorts alphabetically after it, all 46 authenticated routes were requested
        # logged out: 46 x 307-to-login, every assertion satisfied, a real 500 sailing through 417 tests.
        #
        # Scoped to GET by STRUCTURE: a POST/PUT/DELETE that always redirects is post-redirect-get and
        # correct, so excluding it needs no allowlist entry and cannot rot.
        methods_by_rid: dict[int, set[str]] = {}
        for _h, m, _p, rid in entries:
            methods_by_rid.setdefault(rid, set()).add(m)
        bounced = {
            rid: (p_, sorted(_REDIRECTS[rid]))
            for (_h, _m, p_, rid) in entries
            if rid in _REDIRECTS
            and rid not in _RENDERED
            and "GET" in methods_by_rid.get(rid, set())
            and p_ not in EXPECT_3XX
            and p_ not in EXEMPT
        }
        if bounced and _session_is_narrowed(session):
            # A whole-suite verdict: a subset may request a route only signed out while the full suite
            # also requests it signed in.
            _say(
                session,
                f"luxarch route-smoke: not evaluated — {len(bounced)} GET route(s) saw only redirects, "
                "but this run selected a SUBSET of the suite. Run the full suite to certify.",
            )
        elif bounced:
            # Group by target. One route redirecting is business logic; a dozen routes redirecting to the
            # SAME page is a gate, and naming that page turns a list of failures into one diagnosis.
            targets: dict[str, int] = {}
            for _p, obs in bounced.values():
                for _st, loc in obs:
                    targets[loc] = targets.get(loc, 0) + 1
            lines = sorted(
                f"GET  {p_}  -> "
                + ", ".join(f"{st} -> {loc or '(no Location)'}" for st, loc in obs)
                for p_, obs in bounced.values()
            )
            shared = max(targets.items(), key=lambda kv: kv[1]) if targets else ("", 0)
            hint = ""
            if shared[1] >= 3:
                hint = (
                    f"\n{shared[1]} of them redirect to the SAME target ({shared[0]}). That is the shape "
                    "of an AUTHENTICATION bounce, not of business logic — the usual cause is a shared, "
                    "session-scoped client that some earlier test logged out and never signed back in. "
                    "Check whether a logout test leaves the fixture authenticated for the files that sort "
                    "after it."
                )
            session.exitstatus = 1
            raise SystemExit(
                f"luxarch route-smoke: {len(bounced)} GET route(s) NEVER returned a non-redirect to the "
                "suite. The request was recorded, so coverage looks satisfied — but a 3xx means the "
                "HANDLER did not run, so nothing in it was exercised and a deprecation or a broken "
                "template inside it ships latent. Request them in a state that renders, or list a route "
                "that redirects BY DESIGN in EXPECT_3XX with a reason:\n  "
                + "\n  ".join(lines)
                + hint
                + "\nSee luxarch --playbook route-smoke."
            )
        # Covered iff THAT route object was exercised (id match) — the two sides agree by construction. One
        # route object reached under N hostnames is ONE route to cover, so collapse on route identity (rid)
        # — else a Host()-composed app reports the same uncovered route once per host (the v8 false positive).
        # The INVERSE check, and it is the more dangerous direction. Subtracting EXEMPT from the
        # registered routes trusted the list without ever asking whether the exempted route EXISTS. A
        # repo carried `/metrics` in EXEMPT from onboarding, commented "prometheus scrape — no behaviour
        # to assert", and the route was never registered: `get_metrics()` had no caller and the registry
        # could never be scraped. That survived onboarding, a full guard burn-down, and
        # `fw.route_smoke_wired` reporting PASS throughout, and was found only by reading /metrics by
        # hand. The exemption did not merely fail to catch the gap — it is WHY nothing looked wrong: a
        # missing route with no exemption reads as untested or absent, while a missing route WITH one
        # reads as a deliberate, reviewed decision.
        #
        # A whole-suite verdict too, so a narrowed run does not give it: a test module may mount a route
        # for its own duration (a deliberate-500 router for the error handler), and a subset that skips
        # that module never registers it.
        # Mounts included on purpose: a mount IS a registered surface, so exempting one is legitimate.
        registered_paths = {p for (_h, _m, p, _rid) in entries}
        # `app.mount("/metrics", ...)` serves at `/metrics/`; a redirect from `/metrics` is the normal
        # shape, so accept either spelling in EXEMPT rather than making the trailing slash load-bearing.
        registered_paths |= {p.rstrip("/") for p in registered_paths}
        registered_paths |= {p + "/" for p in registered_paths if not p.endswith("/")}
        # Every path list gets this, not just EXEMPT. The `/metrics` case was about EXEMPT, but EXPECT_5XX has
        # carried the identical hazard since it was added and nothing checked it: a path naming no
        # registered route reads as a reviewed decision while actually hiding the route's absence. Fixing
        # one instance of a class and leaving its siblings is how the same bug gets reported twice.
        stale = sorted(
            f"{name}: {path}"
            for name, paths in (
                ("EXEMPT", EXEMPT),
                ("EXPECT_5XX", EXPECT_5XX),
                ("EXPECT_3XX", EXPECT_3XX),
            )
            for path in paths - registered_paths
        )
        if stale and _session_is_narrowed(session):
            _say(
                session,
                f"luxarch route-smoke: not evaluated — {len(stale)} exemption path(s) match no route "
                "registered by this run, which selected a SUBSET of the suite. Run the full suite to "
                "certify.",
            )
        elif stale:
            session.exitstatus = 1
            raise SystemExit(
                "luxarch route-smoke: "
                f"{len(stale)} exemption path(s) match no registered route — the entry is describing a "
                "route that does not exist, which HIDES its absence rather than documenting a decision. "
                "Remove the entry, or register the route:\n  "
                + "\n  ".join(stale)
                + "\nSee luxarch --playbook route-smoke."
            )
        missing_by_rid = {
            rid: f"{m:4} {p}"
            for (h, m, p, rid) in entries
            if rid not in _HIT and p not in EXEMPT and m != "MOUNT"
        }
        missing = sorted(missing_by_rid.values())
        if missing and _session_is_narrowed(session):
            _say(
                session,
                f"luxarch route-smoke: not evaluated — {len(missing)} route(s) unrequested, but this run "
                "selected a SUBSET of the suite so that count is meaningless. Run the full suite to certify.",
            )
            return
        if missing:
            session.exitstatus = 1
            raise SystemExit(
                "luxarch route-smoke: "
                f"{len(missing)} registered route(s) were NEVER requested by the suite — a deprecation "
                "in any of them ships latent (fine on the running pin, fatal on the next). Add a test "
                "that requests each, or EXEMPT it with a reason:\n  "
                + "\n  ".join(missing)
                + "\nSee luxarch --playbook route-smoke."
            )

    return (
        pytest_runtest_logreport,
        pytest_testnodedown,
        _session_is_narrowed,
        pytest_sessionfinish,
    )


(
    pytest_runtest_logreport,
    pytest_testnodedown,
    _session_is_narrowed,
    pytest_sessionfinish,
) = _pytest_hooks()
