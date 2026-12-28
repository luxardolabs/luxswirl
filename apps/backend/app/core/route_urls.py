# luxarch:route-urls asset v5 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit route-urls`.
"""Links to the app's routes from code that has no request (fw.urls_from_route_names).

A view builds a link with ``request.app.url_path_for(name, **params)``. A scheduled job's email, a
background task, or a payload a device downloads from is built in core, with no request and no app
in reach, and importing the app object there would make core import the entry point. So the entry
point binds the app ONCE, after every router is included, and core resolves route names through
this module. Declare in pyproject.toml `starlette` beside `fastapi`: this module imports it, and a
package that only arrives through another reds `deps`.

    # app/main.py, after the last include_router
    from app.core.route_urls import bind_route_urls

    bind_route_urls(app)

    # app/services/core/export_core_service.py
    from app.core.route_urls import absolute_url, route_path

    link = absolute_url(settings.base_url, "exports.download", export_id=export.id)
    path = route_path("exports.download", export_id=export.id)  # relative, for a JSON payload

``absolute_url`` joins the deployment's public base URL (a setting, per environment) to the path the
live route table gives the name, so a renamed or moved route changes every link with it, and an
unknown name raises at the call instead of shipping a dead link. Calling either before
``bind_route_urls`` raises: a job that runs in its own process binds the app it serves first.
Binding again replaces the app (a test suite that builds one app per test binds each), and every
parameter is percent-encoded, so a value cannot add a query or a fragment to the link.

A "/" is written as itself, so a ``{p:path}`` parameter carries it. Into a parameter whose convertor
refuses one (Starlette's ``str``, the default ``{slug}``) it raises ``RouteParamRefused``, naming the
route and the parameter and never the value, where Starlette raises a bare ``AssertionError``: the
server decodes ``%2F`` back to "/" before it matches a route, so an encoded one would be a dead link.
A built path with a ``.`` or ``..`` segment raises it too, naming the parameters that make one
(``/u/{slug}`` with ``".."``, ``/files/{p:path}`` with ``"../admin"``, ``/t/{a}.`` with ``"."``):
a browser removes dot segments before it requests the link (``%2E`` as well), so ``/u/..`` is a link
to ``/``, another route. A dot inside a longer segment (``/files/{stem}.txt`` with ``"."``) is no
dot segment and links to its own route. The route name and the base URL are positional-only, so a
route with a ``{name}`` or ``{base_url}`` parameter is filled like any other.
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit

from starlette.applications import Starlette

_BOUND: list[Starlette] = []
# How a route's convertor refuses a value: its check (`assert`) or its parse (`float("_5")`). A
# NAMED tuple: ruff at `target = "py314"` rewrites an inline `except (A, B)` to `except A, B:`, so
# the emitted file would have two canonical forms; a name is target-stable.
_CONVERTOR_REFUSED = (AssertionError, ValueError)


class RouteUrlsNotBound(RuntimeError):
    """A route name was resolved before the entry point called ``bind_route_urls(app)``."""


class RouteParamRefused(ValueError):
    """A parameter's value holds a "/" that its route's parameter cannot carry (``{slug}``, not
    ``{p:path}``): encoded, the server would decode it back to "/" and the link would match no route.
    Or the built path has a ``.`` or ``..`` segment, which a browser resolves to another route's path.
    """


def bind_route_urls(app: Starlette) -> None:
    """Hold ``app`` for request-free resolution; a later bind replaces it (one app per process at a
    time: an entry point binds once, a test suite rebinds the app it builds)."""
    _BOUND[:] = [app]


def route_path(name: str, /, **params: str | int) -> str:
    """The path of the route named ``name`` (``/exports/7/download``), from the live route table."""
    if not _BOUND:
        raise RouteUrlsNotBound(
            f"route {name!r} resolved before bind_route_urls(app) ran in the entry point"
        )
    # `/` stays (a `{p:path}` parameter holds it); `?`, `#`, `%` and whitespace are encoded
    safe = {k: quote(str(v), safe="/:@!$&'()*+,;=-._~") for k, v in params.items()}
    try:
        path = str(_BOUND[0].url_path_for(name, **safe))
    except AssertionError:  # a convertor's check: Starlette's `str` one refuses a "/"
        refused = _refused_slashes(_BOUND[0], name, safe)
        if not refused:
            raise
        raise RouteParamRefused(
            f"route {name!r}: {', '.join(map(repr, refused))} holds a '/', which only a path"
            " parameter ({name:path}) carries; encoded, it would be a link to no route"
        ) from None
    if _dot_segments(path):
        dotted = _dotting(_BOUND[0], name, safe, _dot_segments(path))
        held = f"{', '.join(map(repr, dotted))} makes" if dotted else "its path has"
        raise RouteParamRefused(
            f"route {name!r}: {held} a '.' or '..' segment in the link's path, which a browser"
            " removes before it requests the link, so it would be a link to another route; pass a"
            " value that makes no dot segment (a {name:path} parameter holds a sub-path)"
        )
    return path


def _dot_segments(path: str) -> int:
    """How many "/"-segments of ``path`` are ``.`` or ``..``: what a browser removes before it
    requests the link."""
    return sum(seg in (".", "..") for seg in path.split("/"))


# What a dot is swapped for to ask whether a parameter makes a dot segment: the first one the
# route's convertor takes (a slug convertor that refuses "_" takes "-", a number's takes "0").
_DOT_SWAPS = ("_", "-", "0", "a")


def _dotting(app: Starlette, name: str, safe: dict[str, str], count: int) -> list[str]:
    """The parameters that make a dot segment of the built path, each asked alone: with its dots
    swapped for a character its convertor takes, the path has fewer dot segments. A parameter whose
    convertor takes no swap is not proven either way; when no parameter is proven, every unproven
    one whose value could make a dot segment (`_dot_candidate`) is named."""
    out: list[str] = []
    unproven: list[str] = []
    dotted = [k for k, v in safe.items() if "." in v]
    for key in dotted:
        built = None
        for swap in _DOT_SWAPS:
            try:
                built = str(
                    app.url_path_for(
                        name, **{**safe, key: safe[key].replace(".", swap)}
                    )
                )
            except (
                _CONVERTOR_REFUSED
            ):  # this convertor refuses that character: try the next
                continue
            break
        if built is None:
            unproven.append(key)
        elif _dot_segments(built) < count:
            out.append(key)
    if not out:
        return [k for k in unproven if _dot_candidate(safe[k])]
    return out


def _dot_candidate(value: str) -> bool:
    """Whether ``value`` could make a dot segment: one of its "/"-pieces is one or two dots. A dot
    segment is all dots, so a value whose every piece holds another character (``a.b``) adds to no
    dot segment, wherever it is placed."""
    return any(piece in (".", "..") for piece in value.split("/"))


def _refused_slashes(app: Starlette, name: str, safe: dict[str, str]) -> list[str]:
    """The parameters whose "/" the route's convertor refuses, each asked alone: [] when the route
    refuses the values with no "/" in them too, so the refusal is not about a "/"."""
    slashed = [k for k, v in safe.items() if "/" in v]
    plain = {k: v.replace("/", "_") for k, v in safe.items()}
    try:
        app.url_path_for(name, **plain)
    except _CONVERTOR_REFUSED:
        return []
    refused: list[str] = []
    for key in slashed:
        try:
            app.url_path_for(name, **{**plain, key: safe[key]})
        except _CONVERTOR_REFUSED:
            refused.append(key)
    return refused


def absolute_url(base_url: str, name: str, /, **params: str | int) -> str:
    """``base_url`` (the deployment's public origin, ``https://example.com`` or with a path prefix)
    joined to the route's path. A base that is not an absolute http(s) URL is refused, so a missing
    setting cannot produce a relative link that looks absolute. So is a base holding anything but
    printable ASCII: whitespace, a control character, or an invisible character a URL copied from a
    chat or an editor carries (U+200E, U+200B, U+FEFF, the soft hyphen, a Hangul filler, a braille
    blank), which fails IDNA in a host and percent-encodes into a dead path. Unicode has more
    invisible characters than any list holds, so a base is the ASCII form a link carries: an
    internationalised host as its punycode (`xn--bcher-kva.example`), a path percent-encoded."""
    if any(not 0x21 <= ord(c) <= 0x7E for c in base_url):
        raise ValueError(
            "base_url must be printable ASCII (an internationalised host as its xn-- form, a "
            "path percent-encoded); it carries whitespace, a control character or a "
            f"non-ASCII character: {base_url!r}"
        )
    parts = urlsplit(base_url)
    try:
        _ = parts.port
    except ValueError as e:
        raise ValueError(
            f"base_url has a port that is not a number: {base_url!r}"
        ) from e
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"base_url must be an absolute http(s) URL, not {base_url!r}")
    # by the characters, not the parsed parts: an empty query (`https://ex.com?`) or fragment parses
    # as "", and every link built on it would land after the mark
    if "?" in base_url or "#" in base_url:
        raise ValueError(f"base_url carries a query or fragment: {base_url!r}")
    return base_url.rstrip("/") + route_path(name, **params)
