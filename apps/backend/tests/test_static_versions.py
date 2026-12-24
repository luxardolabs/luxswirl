"""After an upgrade no browser runs a script of the release before it.

A script tag names its version, but the scripts it imports carry none of their own.
So a script that imports others is loaded from its release's own path, which its
relative imports follow, and every static answer is asked about again at each use.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from _paths import BACKEND_ROOT
from app.core.config import settings
from app.main import app
from app.web.template_filters import static_version
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.unit

_JS = BACKEND_ROOT / "static/js"
_TEMPLATES = BACKEND_ROOT / "templates"
_SCRIPT = re.compile(r"""<script\b[^>]*\bsrc=["']([^"']+)["']""")
_IMPORT = re.compile(
    r"""(?:^|[;}])\s*(?:import|export)\b[^'";]*?\bfrom\s*["']([^"']+)["']"""
    r"""|^\s*import\s*["']([^"']+)["']|\bimport\(\s*([^)]*)\)""",
    re.MULTILINE,
)
_VERSION = "{{ static_version }}"
_RELEASE_PATH = f"/static/v/{_VERSION}/"


def _imports(script: str) -> list[str]:
    source = (_JS / script).read_text()
    return [next(filter(None, found)) for found in _IMPORT.findall(source)]


def _loaded() -> dict[str, set[str]]:
    """Each script a page's own tags load, and the URLs they load it from."""
    loaded: dict[str, set[str]] = {}
    for page in sorted(_TEMPLATES.rglob("*.html")):
        for src in _SCRIPT.findall(page.read_text()):
            name = src.partition("?")[0].partition("/js/")[2]
            loaded.setdefault(name, set()).add(src)
    return loaded


def test_every_script_tag_names_its_version() -> None:
    loaded = _loaded()

    assert {"main.js", "login-init.js", "vendor/htmx.min.js"} <= set(loaded)
    unversioned = {
        src
        for sources in loaded.values()
        for src in sources
        if not src.endswith(f"?v={_VERSION}")
    }
    assert unversioned == set()


def test_every_imported_script_is_loaded_from_its_release_s_path() -> None:
    loaded = _loaded()
    outside: set[tuple[str, str]] = set()
    seen: set[str] = set()
    waiting = [name for name in loaded if _imports(name)]
    for name in waiting:
        outside |= {
            (name, src) for src in loaded[name] if not src.startswith(_RELEASE_PATH)
        }
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        for spec in _imports(name):
            if not spec.startswith(("./", "../")):
                outside.add((name, spec))
                continue
            waiting.append(
                posixpath.normpath(posixpath.join(posixpath.dirname(name), spec))
            )

    assert {"check-form.js", "panel-form.js", "vendor/three.module.js"} <= seen
    assert outside == set()


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c


@pytest.mark.parametrize("base", ["/static", "/static/v/one", "/static/v/two"])
@pytest.mark.parametrize("asset", ["js/panel-form.js", "js/vendor/htmx.min.js"])
async def test_a_static_file_is_asked_about_at_each_use(
    client: AsyncClient, base: str, asset: str
) -> None:
    first = await client.get(f"{base}/{asset}")
    again = await client.get(
        f"{base}/{asset}", headers={"If-None-Match": first.headers["etag"]}
    )

    assert first.content == (BACKEND_ROOT / "static" / asset).read_bytes()
    assert first.headers["cache-control"] == "no-cache"
    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("path", ["/static/v/one", "/static/v/one/js/../../main.py"])
async def test_the_release_path_serves_static_files_alone(
    client: AsyncClient, path: str
) -> None:
    assert (await client.get(path)).status_code == 404


async def test_a_page_loads_its_scripts_from_the_running_release(
    client: AsyncClient,
) -> None:
    page = (await client.get("/login", follow_redirects=True)).text
    (src,) = re.findall(r'src="(/static/v/[^"]+/js/login-init\.js\?v=[^"]+)"', page)
    release = src.split("/")[3]

    assert release
    assert src.endswith(f"?v={release}")
    assert (await client.get(src)).status_code == 200


def test_the_version_is_the_commit_the_image_was_built_from(tmp_path: Path) -> None:
    assert static_version("0a1b2c3d", tmp_path) == "0a1b2c3d"


@pytest.mark.parametrize("unstamped", ["", "local", "unknown"])
def test_an_unstamped_build_is_versioned_by_its_files(
    unstamped: str, tmp_path: Path
) -> None:
    script = tmp_path / "js" / "a.js"
    script.parent.mkdir()
    script.write_text("one")
    before = static_version(unstamped, tmp_path)
    assert static_version(unstamped, tmp_path) == before

    script.write_text("two")

    assert before not in {"", unstamped}
    assert static_version(unstamped, tmp_path) != before
