"""A public status page's stored logo URL stays inside its image's src.

`config.branding.logo_url` is free JSON an editor stores, rendered into
`<img src>` on an unauthenticated page. Autoescaping keeps every quote and
angle bracket inside the attribute, so a stored value cannot add an attribute
(an Alpine `x-init`, which the page's `'unsafe-eval'` would run) or markup. A
`javascript:` URL in an image's src runs nothing, and the page's CSP
(`img-src 'self' data: https:`) does not load it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.main import app
from app.models.status_page_model import StatusPage
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

BREAKOUT = 'x.png" x-init="alert(1)" data-x="'
MARKUP = 'x.png"><div id="pwned"></div><img src="'


@pytest_asyncio.fixture
async def anonymous(db: AsyncSession) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        yield c


async def _page(db: AsyncSession, slug: str, logo_url: str) -> StatusPage:
    page = StatusPage(
        name="Public",
        slug=slug,
        is_public=True,
        items=[],
        config={"status_bar_minutes": 60, "branding": {"logo_url": logo_url}},
    )
    db.add(page)
    await db.flush()
    return page


@pytest.mark.parametrize("logo_url", [BREAKOUT, MARKUP])
async def test_a_stored_logo_url_cannot_leave_the_src_attribute(
    anonymous: AsyncClient, db: AsyncSession, logo_url: str
) -> None:
    page = await _page(db, f"logo-{len(logo_url)}", logo_url)

    resp = await anonymous.get(f"/status/{page.slug}")

    assert resp.status_code == 200, resp.text[:500]
    assert 'x-init="alert(1)"' not in resp.text
    assert 'id="pwned"' not in resp.text
    assert 'src="x.png&#34;' in resp.text


async def test_a_javascript_logo_url_is_not_an_image_the_page_loads(
    anonymous: AsyncClient, db: AsyncSession
) -> None:
    page = await _page(db, "logo-js", "javascript:alert(1)")

    resp = await anonymous.get(f"/status/{page.slug}")

    assert resp.status_code == 200, resp.text[:500]
    csp = resp.headers["Content-Security-Policy"]
    img_src = next(d for d in csp.split("; ") if d.startswith("img-src "))
    assert img_src.split()[1:] == ["'self'", "data:", "https:"]
