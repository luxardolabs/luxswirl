"""What whoever has a group's key alone can put before others."""

from __future__ import annotations

from urllib.parse import quote

import pytest
from app.models.status_page_model import StatusPage
from app.services.views.status_pages_view_service import public_renders
from fixtures.heartbeat_groups import make_group, the_jobs_machine
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

NAME = "We were hacked, call evil.example"


@pytest.mark.parametrize(
    ("said", "status"), [("", 200), ("&tags=backup", 200), ("&tags=customer", 422)]
)
async def test_a_key_puts_nothing_on_a_public_page(
    db: AsyncSession, said: str, status: int
) -> None:
    """The page shows what is tagged `customer`; the group's own tag is another."""
    public_renders.clear()
    page = StatusPage(
        name="Shop",
        slug="shop",
        is_public=True,
        items=[
            {
                "type": "group",
                "order": 0,
                "name": "Shop",
                "filter": {"tags": ["customer"]},
            }
        ],
    )
    db.add(page)
    _, path = await make_group(
        db, defaults={"period_seconds": 86_400, "tags": ["backup"]}
    )
    async with the_jobs_machine() as http:
        made = await http.post(f"{path}/{quote(NAME)}?create=1{said}")
        assert made.status_code == status, made.text
        shown = await http.get("/status/shop")
    assert shown.status_code == 200, shown.text[:300]
    assert "We were hacked" not in shown.text
