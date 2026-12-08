"""The one error handler answers each request the way its caller reads it.

app/web/exception_handlers.py (luxarch --emit exception-handler), installed in
app/main.py: an /api path gets the JSON API's one error model, an HTMX request a
partial it swaps (marked HX-Error-Swap), a page the branded error page; and an
HTTP error off the API goes to the app's own web answer (web_error) only for a
browser or an HTMX request, never for a redirect or a machine client.
"""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.main import app
from app.web.exception_handlers import (
    general_exception_handler,
    http_exception_handler,
    validation_exception_handler,
    web_error,
)
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from starlette.requests import Request

pytestmark = pytest.mark.unit


def _request(path: str, headers: dict[str, str] | None = None) -> Request:
    return Request(
        {
            "type": "http",
            "app": app,
            "method": "GET",
            "scheme": "https",
            "server": (settings.allowed_hosts[0], 443),
            "path": path,
            "root_path": "",
            "query_string": b"",
            "headers": [
                (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
            ],
        }
    )


HTMX = {"HX-Request": "true"}
BROWSER = {"Accept": "text/html,application/xhtml+xml"}


async def test_an_unexpected_error_on_the_api_is_the_one_error_model() -> None:
    response = await general_exception_handler(
        _request("/api/v1/admin/checks"), RuntimeError("boom")
    )

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/json")
    assert b'"error":"INTERNAL_ERROR"' in bytes(response.body)
    assert b"boom" not in bytes(response.body)


@pytest.mark.parametrize(
    ("headers", "marked", "shows"),
    [
        (HTMX, True, b"An unexpected error occurred"),
        (BROWSER, False, b"Something went wrong"),
    ],
)
async def test_an_unexpected_error_on_a_page_renders_the_error_template(
    headers: dict[str, str], marked: bool, shows: bytes
) -> None:
    response = await general_exception_handler(
        _request("/dashboard", headers), RuntimeError("boom")
    )

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("text/html")
    assert ("HX-Error-Swap" in response.headers) is marked
    assert shows in bytes(response.body)
    assert b"boom" not in bytes(response.body)
    assert response.headers["Cache-Control"] == "no-store"


def _refusal() -> RequestValidationError:
    return RequestValidationError(
        [
            {
                "type": "missing",
                "loc": ("body", "name"),
                "msg": "Field required",
                "input": {},
            }
        ]
    )


async def test_a_refused_request_on_the_api_names_the_field_and_kind() -> None:
    response = await validation_exception_handler(
        _request("/api/v1/admin/checks"), _refusal()
    )

    assert response.status_code == 422
    # Field path and kind, never the value. With no route matched here, no
    # model declares the field, so its name is withheld as "(key)" too.
    assert b'"errors":[{"loc":"body.(key)","type":"missing"}]' in bytes(response.body)


@pytest.mark.parametrize(("headers", "marked"), [(HTMX, True), (BROWSER, False)])
async def test_a_refused_request_on_a_page_renders_the_validation_template(
    headers: dict[str, str], marked: bool
) -> None:
    response = await validation_exception_handler(
        _request("/checks/create", headers), _refusal()
    )

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("text/html")
    assert ("HX-Error-Swap" in response.headers) is marked


async def test_an_http_error_on_the_api_keeps_its_status_and_headers() -> None:
    exc = HTTPException(404, detail="Job not found", headers={"X-Probe": "1"})

    response = await http_exception_handler(_request("/api/v1/admin/jobs/x"), exc)

    assert response.status_code == 404
    assert response.headers["X-Probe"] == "1"
    assert b'"error":"NOT_FOUND"' in bytes(response.body)
    assert b'"message":"Job not found"' in bytes(response.body)


def test_web_error_answers_a_browser_and_an_htmx_request() -> None:
    page = web_error(_request("/settings", BROWSER), HTTPException(403, "No"), 403)
    toast = web_error(_request("/settings", HTMX), HTTPException(403, "No"), 403)

    assert page is not None and page.status_code == 403
    assert toast is not None and toast.headers["HX-Reswap"] == "none"


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        (BROWSER, 303),  # a redirect the auth dependencies raise: no error
        ({"Accept": "text/plain"}, 401),  # a Prometheus scrape of /metrics
    ],
)
def test_web_error_leaves_redirects_and_machine_clients_to_the_default(
    headers: dict[str, str], status: int
) -> None:
    assert (
        web_error(_request("/metrics", headers), HTTPException(status), status) is None
    )
