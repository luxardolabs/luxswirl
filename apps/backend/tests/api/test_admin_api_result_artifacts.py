"""A result's screenshot and trace over the admin API and MCP: an editor's, opened
only through the result's own check, an image as one an assistant can look at and
anything else as an address to download it from."""

from __future__ import annotations

import base64
import json
import struct
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.main import app
from app.models.check_artifact_model import CheckArtifact
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import CheckArtifactType
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.mcp_wire import McpCaller, mcp_http, user_with_token
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@asynccontextmanager
async def web_client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as client:
        yield client


def _chunk(name: bytes, body: bytes) -> bytes:
    checksum = struct.pack(">I", zlib.crc32(name + body))
    return struct.pack(">I", len(body)) + name + body + checksum


def _png(width: int = 64, height: int = 48, padding: int = 0) -> bytes:
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    lines = (b"\0" + b"\x7f" * (width * 3)) * height
    return (
        _SIGNATURE
        + _chunk(b"IHDR", header)
        + (_chunk(b"tEXt", b"\0" * padding) if padding else b"")
        + _chunk(b"IDAT", zlib.compress(lines))
        + _chunk(b"IEND", b"")
    )


def _broken(where: int) -> bytes:
    whole = _png()
    return whole[:where] + bytes([whole[where] ^ 0xFF]) + whole[where + 1 :]


def _without_its_picture() -> bytes:
    return _png()[:33] + _chunk(b"IEND", b"")


def _bomb() -> bytes:
    """A small image whose data unpacks to far more than its size."""
    packed = zlib.compress(b"\0" * 50_000_000)
    return _png()[:33] + _chunk(b"IDAT", packed) + _chunk(b"IEND", b"")


class Scene:
    def __init__(self, check: Check, result: CheckResult) -> None:
        self.check = check
        self.result = result

    def path(self, artifact: UUID, *, check: UUID | None = None) -> str:
        return (
            f"/api/v1/admin/checks/{check or self.check.id}/results/"
            f"{self.result.id}/artifacts/{artifact}"
        )


async def _scene(db: AsyncSession) -> Scene:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type="synthetic")
    db.add(check)
    await db.flush()
    result = make_check_result(
        check_id=check.id,
        agent_id=agent.id,
        success=False,
        metrics=json.dumps({"synthetic": {"status": "failed"}}),
    )
    db.add(result)
    await db.flush()
    return Scene(check, result)


async def _artifact(
    db: AsyncSession,
    scene: Scene,
    data: bytes,
    kind: CheckArtifactType = CheckArtifactType.SCREENSHOT,
) -> UUID:
    image = kind == CheckArtifactType.SCREENSHOT
    artifact = CheckArtifact(
        id=uuid4(),
        check_id=scene.check.id,
        check_result_id=scene.result.id,
        check_result_timestamp=scene.result.timestamp,
        artifact_type=kind,
        content_type="image/png" if image else "application/zip",
        filename='shot".png' if image else "trace.zip",
        size_bytes=len(data),
        data=data,
        created_at=scene.result.timestamp,
        updated_at=scene.result.timestamp,
    )
    db.add(artifact)
    await db.flush()
    return artifact.id


async def _get(http: AsyncClient, token: str, path: str) -> Any:
    return await http.get(path, headers={"Authorization": f"Bearer {token}"})


# ── the admin API ────────────────────────────────────────────────────────────


async def test_a_result_names_where_each_artifact_is_read_and_it_is_served_there(
    db: AsyncSession,
) -> None:
    scene = await _scene(db)
    shot = await _artifact(db, scene, _png())
    trace = await _artifact(db, scene, b"PK\x03\x04zip", CheckArtifactType.TRACE)
    _, token = await user_with_token(db, "editor", ["checks:read"])

    async with web_client() as http:
        detail = await _get(
            http,
            token,
            f"/api/v1/admin/checks/{scene.check.id}/results/{scene.result.id}",
        )
        paths = {a["id"]: a["content_path"] for a in api_body(detail)["artifacts"]}
        image = await _get(http, token, paths[str(shot)])
        archive = await _get(http, token, paths[str(trace)])

    assert image.status_code == 200
    assert (image.content, image.headers["content-type"]) == (_png(), "image/png")
    assert image.headers["content-disposition"].startswith('inline; filename="shot_.')
    assert image.headers["x-content-type-options"] == "nosniff"
    assert archive.content == b"PK\x03\x04zip"
    assert archive.headers["content-type"] == "application/zip"
    assert archive.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
async def test_a_viewer_opens_none(db: AsyncSession, role: str) -> None:
    scene = await _scene(db)
    shot = await _artifact(db, scene, _png())
    _, token = await user_with_token(db, role, ["*"])

    async with web_client() as http:
        answer = await _get(http, token, scene.path(shot))

    assert answer.status_code == (403 if role == "viewer" else 200), answer.text


async def test_an_artifact_is_read_only_through_its_own_check_and_result(
    db: AsyncSession,
) -> None:
    scene, other = await _scene(db), await _scene(db)
    shot = await _artifact(db, scene, _png())
    _, token = await user_with_token(db, "admin", ["*"])

    async with web_client() as http:
        answers = [
            await _get(http, token, path)
            for path in (
                scene.path(shot, check=other.check.id),
                other.path(shot),
                scene.path(uuid4()),
            )
        ]

    assert [answer.status_code for answer in answers] == [404, 404, 404]


async def test_a_token_that_may_not_read_checks_opens_none(db: AsyncSession) -> None:
    scene = await _scene(db)
    shot = await _artifact(db, scene, _png())
    _, token = await user_with_token(db, "admin", ["alerts:read"])

    async with web_client() as http:
        answer = await _get(http, token, scene.path(shot))

    assert answer.status_code == 403


# ── MCP ──────────────────────────────────────────────────────────────────────


async def _opened(db: AsyncSession, scene: Scene, artifact: UUID) -> list[Any]:
    _, token = await user_with_token(db, "editor", ["checks:read"])
    async with mcp_http() as http:
        result = await McpCaller(http, token).rpc(
            "tools/call",
            {
                "name": "get_check_artifact",
                "arguments": {
                    "check_id": str(scene.check.id),
                    "result_id": str(scene.result.id),
                    "artifact_id": str(artifact),
                },
            },
        )
    assert not result["isError"], result
    content: list[Any] = result["content"]
    return content


async def test_a_screenshot_is_an_image_the_assistant_looks_at(
    db: AsyncSession,
) -> None:
    scene = await _scene(db)
    shot = await _artifact(db, scene, _png())

    about, image = await _opened(db, scene, shot)

    said = json.loads(about["text"])
    assert (image["type"], image["mimeType"]) == ("image", "image/png")
    assert base64.b64decode(image["data"]) == _png()
    assert said["filename"] == 'shot".png'
    assert said["url"] == f"http://testserver/artifacts/{shot}/view"


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (_png(padding=4_000_000), "MB"),
        (_png(height=9_000), "9000"),
        (b"no image at all", "PNG"),
        (_png()[:20], "PNG"),
        (_png(width=0), "PNG"),
        (_png()[: len(_png()) // 2], "PNG"),
        (_png()[:-12], "PNG"),
        (_broken(60), "PNG"),
        (_without_its_picture(), "PNG"),
        (_bomb(), "PNG"),
    ],
    ids=[
        "heavy",
        "tall",
        "not-an-image",
        "cut-short",
        "empty",
        "half",
        "no-end",
        "bad-checksum",
        "no-picture",
        "unpacks-to-too-much",
    ],
)
async def test_an_image_an_assistant_cannot_take_is_an_address(
    db: AsyncSession, data: bytes, why: str
) -> None:
    scene = await _scene(db)
    shot = await _artifact(db, scene, data)

    (about,) = await _opened(db, scene, shot)

    said = json.loads(about["text"])
    assert why in said["not_shown"]
    assert said["url"].endswith(f"/artifacts/{shot}/view")


async def test_a_trace_is_an_address(db: AsyncSession) -> None:
    scene = await _scene(db)
    trace = await _artifact(db, scene, b"PK\x03\x04", CheckArtifactType.TRACE)

    (about,) = await _opened(db, scene, trace)

    said = json.loads(about["text"])
    assert said["url"].endswith(f"/artifacts/{trace}/view")
    assert said["content_path"] == scene.path(trace)


async def test_the_tool_is_an_editors_and_holds_to_the_results_own_check(
    db: AsyncSession,
) -> None:
    scene, other = await _scene(db), await _scene(db)
    shot = await _artifact(db, scene, _png())
    _, viewer = await user_with_token(db, "viewer", ["*:read"])
    _, editor = await user_with_token(db, "editor", ["*"])
    arguments = {"result_id": str(scene.result.id), "artifact_id": str(shot)}

    async with mcp_http() as http:
        assert "get_check_artifact" not in await McpCaller(http, viewer).tools()
        denied = await McpCaller(http, viewer).refused(
            "get_check_artifact", check_id=str(scene.check.id), **arguments
        )
        foreign = await McpCaller(http, editor).refused(
            "get_check_artifact", check_id=str(other.check.id), **arguments
        )

    assert denied.startswith("FORBIDDEN")
    assert "has no result" in foreign
