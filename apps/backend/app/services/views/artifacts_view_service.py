"""
Artifacts view service — context building for the artifacts web UI.

Mediates between web routers and `ArtifactCoreService` core, plus assembles the
template context for the trace viewer (filename, size formatting).
"""

import shlex
from typing import Any
from uuid import UUID

from fastapi import Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.content_disposition import content_disposition
from app.core.telemetry import spanned
from app.schemas.auth_schema import AuthedUser
from app.services.core.artifact_core_service import (
    NO_LONGER_KEPT,
    ArtifactCoreService,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.artifacts")


def _trace_cli_command(filename: str) -> str:
    """The shell command that opens a trace, for an operator to paste.

    An agent chooses the filename, so the shell must read it as one argument. A name
    starting with `-` would read as an option, so it is given as a path.
    """
    path = f"./{filename}" if filename.startswith("-") else filename
    return f"playwright show-trace {shlex.quote(path)}"


class ArtifactsViewService:
    """View-layer wrapper for artifact endpoints."""

    @staticmethod
    @spanned()
    async def build_artifact_download_response(
        db: AsyncSession, artifact_id: UUID
    ) -> Response:
        """Serve an artifact's bytes inline, or a 404 that says why it is gone."""
        artifact = await ArtifactCoreService.get_artifact_content(db, artifact_id)
        if artifact is None:
            return Response(
                content=NO_LONGER_KEPT,
                status_code=404,
                media_type="text/plain",
            )
        return Response(
            content=artifact.data,
            media_type=artifact.content_type,
            headers={
                "Content-Disposition": content_disposition("inline", artifact.filename),
                "Content-Length": str(artifact.size_bytes),
            },
        )

    @staticmethod
    @spanned()
    async def build_trace_viewer_context(
        db: AsyncSession,
        artifact_id: UUID,
        request: Request,
        current_user: AuthedUser,
    ) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        """
        Build template context for the Playwright trace viewer.

        Returns (context, error). On error, context is None and error is the 4xx
        status and the human-readable text the router answers.
        """
        artifact = await ArtifactCoreService.get_artifact(db, artifact_id)
        if artifact is None:
            return None, (404, NO_LONGER_KEPT)
        if artifact.artifact_type != "trace":
            return None, (400, "This viewer only supports Playwright trace files")

        context = {
            "request": request,
            "current_user": current_user,
            "artifact_id": str(artifact_id),
            "filename": artifact.filename,
            "cli_command": _trace_cli_command(artifact.filename),
            "size_kb": round(artifact.size_bytes / 1024, 1),
            # .path, not str(): url_for returns an absolute url from the
            # request's scheme/host, which behind TLS-terminating nginx can emit
            # http:// into an https:// page.
            "download_url": request.url_for(
                "artifacts.show", artifact_id=artifact_id
            ).path,
        }
        return context, None
