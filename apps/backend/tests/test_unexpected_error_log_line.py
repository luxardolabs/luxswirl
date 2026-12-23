"""An unexpected OSError's log line says which route failed, as any other error's does,
and withholds a validation error's input."""

from __future__ import annotations

import logging
import traceback

import pytest
from app.main import app
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

SECRET = "-".join(
    ["S3CRET", "INPUT"]
)  # built, so no source line of a traceback holds it


pytestmark = pytest.mark.integration


class _Body(BaseModel):
    n: int


async def _logged(
    exc: Exception, app_logs: list[logging.LogRecord]
) -> logging.LogRecord:
    async def fails() -> None:
        try:
            _Body.model_validate({"n": SECRET})
        except ValueError as cause:
            raise exc from cause

    app.add_api_route("/api/zz/{key}", fails, methods=["GET"], response_model=None)
    app.router.routes.insert(0, app.router.routes.pop())
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://test",
        ) as client:
            resp = await client.get("/api/zz/1")
    finally:
        app.router.routes.pop(0)
    assert resp.status_code == 500
    [record] = [r for r in app_logs if r.levelno == logging.ERROR]
    return record


# RuntimeError is the control: the general handler answers it.
ERRORS = [RuntimeError("x"), FileNotFoundError(2, "No such file")]


@pytest.mark.parametrize("exc", ERRORS, ids=["control", "oserror"])
async def test_the_log_line_names_the_route(
    exc: Exception, app_logs: list[logging.LogRecord]
) -> None:
    record = await _logged(exc, app_logs)
    assert getattr(record, "route", None) == "/api/zz/{key}"


@pytest.mark.parametrize("exc", ERRORS, ids=["control", "oserror"])
async def test_the_traceback_withholds_validation_input(
    exc: Exception, app_logs: list[logging.LogRecord]
) -> None:
    record = await _logged(exc, app_logs)
    assert record.exc_info
    assert SECRET not in "".join(traceback.format_exception(*record.exc_info))
