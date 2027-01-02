"""
Artifacts router — web UI for viewing check artifacts.

Editors and admins only: a screenshot or a Playwright trace records the pages a
check drove, login forms included, and bytes cannot be masked for a viewer.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import enrich_span_from_user
from app.db import get_db
from app.services.views.artifacts_view_service import ArtifactsViewService
from app.shared.logger import get_logger
from app.web.deps import EditorUserWeb
from app.web.templates import templates

logger = get_logger("luxswirl.web.routers.artifacts")

router = APIRouter(tags=["Web UI - Artifacts"])


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/artifacts/{artifact_id}/view",
    response_class=Response,
    include_in_schema=False,
    name="artifacts.show",
)
async def view_artifact(
    artifact_id: Annotated[UUID, Path(description="Artifact UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """View/download artifact binary data from web UI (editors and admins)."""
    enrich_span_from_user(current_user)
    return await ArtifactsViewService.build_artifact_download_response(db, artifact_id)


# route-smoke: requested by the route-table sweep (tests/route_smoke)
@router.get(
    "/artifacts/{artifact_id}/viewer",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="artifacts.trace_viewer",
)
async def trace_viewer(
    request: Request,
    artifact_id: Annotated[UUID, Path(description="Artifact UUID")],
    current_user: EditorUserWeb,
    db: Annotated[AsyncSession, Depends(get_db, scope="function")],
) -> Response:
    """Serve the Playwright trace viewer page (editors and admins)."""
    enrich_span_from_user(current_user)
    context, error = await ArtifactsViewService.build_trace_viewer_context(
        db, artifact_id, request, current_user
    )
    if error is not None:
        status_code, message = error
        return Response(
            content=message, status_code=status_code, media_type="text/plain"
        )

    return templates.TemplateResponse(request, "pages/trace_viewer.html", context)
