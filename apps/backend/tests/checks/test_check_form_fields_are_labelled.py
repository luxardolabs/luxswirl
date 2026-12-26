"""Every field a person fills in the check form, and in the dashboard's bulk edit, has a label
that names it to a screen reader and takes the click."""

from __future__ import annotations

import re

import pytest
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_FIELD = re.compile(r"<(?:input|select|textarea)\b[^>]*>", re.S)
_ATTR = re.compile(r'\s([\w-]+)="([^"]*)"')
_WRAPPED = re.compile(r"<label\b[^>]*>(?:(?!</label>).)*</label>", re.S)


@pytest.mark.parametrize("path", ["/checks/create-form", "/dashboard"])
async def test_each_field_has_its_own_label(db: AsyncSession, path: str) -> None:
    async with web_client_as(db, "editor") as client:
        page = await client.get(path)
    assert page.status_code == 200
    named = re.findall(r'<label\b[^>]*\sfor="([^"]+)"', page.text)
    ids = re.findall(r'\sid="([^"]+)"', page.text)
    inside = set(
        _FIELD.findall(" ".join(w[0] for w in _WRAPPED.finditer(page.text)))
    )

    unnamed = []
    for field in _FIELD.findall(page.text):
        attrs = dict(_ATTR.findall(field))
        if attrs.get("type") == "hidden" or field in inside:
            continue
        if not {"aria-label", "aria-labelledby"} & attrs.keys() and (
            attrs.get("id") not in named
        ):
            unnamed.append(attrs.get("name") or attrs.get("id") or field)
    assert not unnamed
    assert [i for i in named if ids.count(i) != 1] == []
