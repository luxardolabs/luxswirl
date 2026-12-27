"""A viewer reads a failed result's kind, never the text the target sent.

The agent reports each failure's kind (`error_type`, `CheckFailureKind`) beside
its error. Wherever a result has a kind in the vocabulary, a viewer reads the
kind's label (the server's own text) in place of the masked error: a single
result through the admin API and the check panel, and a history bucket whose
failed results all carry one. A result with no kind (an older agent's) is read
masked as before, and editors read the error whole.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from app.core.check_failure import ERROR_TYPE_SHOWN, shown_error_type
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.rate_limit import limiter
from app.core.target_origin import bucket_error, masked_error
from app.main import app
from app.models.check_result_model import CheckResult
from app.models.enum_model import CheckErrorType, CheckFailureKind
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.api_token_core_service import ApiTokenCoreService
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.check_result_core_service import CheckResultCoreService
from app.shared import check_error as agent_vocabulary
from app.shared.check_error import error_category
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check, make_check_result, make_user
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

CHECKS = "/api/v1/admin/checks"
SECRET_PATH = "tenant-7f3a-private-path"
# A refusal a target sent, quoting a URL whose path no credential pattern names.
TARGET_TEXT = (
    f"Status code 403 != expected 200: see https://api.example.net/{SECRET_PATH}"
)


# ── the vocabulary ─────────────────────────────────────────────────────────


@pytest.mark.unit
def test_the_server_and_the_agent_hold_the_same_vocabulary() -> None:
    """The agent sends its own copy's values (`apps/shared/check_error.py`); the
    server stores and labels its own (`enum_model`): both name the same set."""
    assert [m.value for m in CheckFailureKind] == [
        m.value for m in agent_vocabulary.CheckFailureKind
    ]
    assert [m.value for m in CheckErrorType] == [
        m.value for m in agent_vocabulary.CheckErrorType
    ]


@pytest.mark.unit
def test_every_kind_has_a_label() -> None:
    assert set(ERROR_TYPE_SHOWN) == set(CheckFailureKind)


@pytest.mark.unit
def test_every_kind_falls_in_a_category() -> None:
    assert {error_category(kind) for kind in CheckFailureKind} <= set(CheckErrorType)
    assert error_category(None) is None


@pytest.mark.unit
def test_the_original_kinds_are_their_own_category() -> None:
    for category in CheckErrorType:
        assert (
            error_category(agent_vocabulary.CheckFailureKind(category.value))
            == category
        )


@pytest.mark.unit
def test_a_kind_outside_the_vocabulary_has_no_label() -> None:
    assert shown_error_type("http_status") == "Unexpected HTTP status"
    assert shown_error_type("made_up") is None
    assert shown_error_type(None) is None


# ── one result ─────────────────────────────────────────────────────────────


@pytest.mark.unit
def test_a_result_with_a_kind_reads_as_its_label() -> None:
    shown = masked_error(
        TARGET_TEXT,
        None,
        ran_synthetic=False,
        configured=(),
        error_kind=CheckFailureKind.HTTP_STATUS,
    )
    assert shown == "Unexpected HTTP status"


@pytest.mark.unit
def test_control_a_result_without_a_kind_reads_masked_text() -> None:
    """The control: no kind keeps the text, each URL in it cut to its host."""
    shown = masked_error(TARGET_TEXT, None, ran_synthetic=False, configured=())
    assert shown == "Status code 403 != expected 200: see https://api.example.net/..."


@pytest.mark.unit
def test_an_unknown_kind_reads_as_masked_text() -> None:
    shown = masked_error(
        "Connection refused", None, ran_synthetic=False, configured=(), error_kind="x"
    )
    assert shown == "Connection refused"


@pytest.mark.unit
def test_a_synthetic_run_reads_as_its_failure_type_whatever_its_kind() -> None:
    shown = masked_error(
        f"Synthetic check failed: TimeoutError: {SECRET_PATH}",
        None,
        ran_synthetic=True,
        configured=(),
        error_kind=CheckFailureKind.TIMEOUT_ERROR,
    )
    assert SECRET_PATH not in shown
    assert shown.startswith("Synthetic check failed")


@pytest.mark.unit
def test_a_run_the_agent_had_no_process_for_says_so_a_synthetic_one_too() -> None:
    """It is the agent's trouble, and the label is the server's own text."""
    shown = masked_error(
        f"Playwright initialization failed: {SECRET_PATH}",
        {"synthetic": {"error_type": "Exception"}},
        ran_synthetic=True,
        configured=(),
        error_kind="agent_no_process",
    )
    assert shown == "The agent could not start a process"


@pytest.mark.unit
def test_a_synthetic_checks_history_says_the_agent_had_no_process() -> None:
    def shown(kinds: list[str | None]) -> str | None:
        return bucket_error(
            [f"Playwright initialization failed: {SECRET_PATH}"],
            {"synthetic": {}},
            size_noted=False,
            nameservers=None,
            error_kinds=kinds,
            masked=True,
            ran_synthetic=True,
            configured=(),
        )

    assert shown(["agent_no_process"]) == "The agent could not start a process"
    assert shown(["agent_no_process", None]) == "Synthetic check failed"


@pytest.mark.unit
def test_a_size_noted_result_with_a_kind_reads_as_its_label() -> None:
    note = json.dumps({"metrics_truncated": True})
    shown = masked_error(
        TARGET_TEXT,
        note,
        ran_synthetic=False,
        configured=(),
        error_kind=CheckFailureKind.CONNECTION_REFUSED,
    )
    assert shown == "Connection refused"


# ── a history bucket ───────────────────────────────────────────────────────


def _bucket(error_kinds: list[str | None], *, masked: bool = True) -> str | None:
    return bucket_error(
        [TARGET_TEXT, "Connection refused"],
        None,
        size_noted=False,
        nameservers=None,
        error_kinds=error_kinds,
        masked=masked,
        ran_synthetic=False,
        configured=(),
    )


@pytest.mark.unit
def test_a_bucket_whose_failures_all_have_kinds_reads_as_their_labels() -> None:
    shown = _bucket(["connection_refused", "http_status"])
    assert shown == "Connection refused; Unexpected HTTP status"


@pytest.mark.unit
def test_a_bucket_with_one_failure_lacking_a_kind_reads_masked_text() -> None:
    shown = _bucket(["http_status", None])
    assert shown is not None
    assert "Status code 403" in shown


@pytest.mark.unit
def test_an_editor_reads_a_bucket_whole() -> None:
    assert SECRET_PATH in (_bucket(["http_status"], masked=False) or "")


# ── through the stack ──────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    limiter.reset()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url=f"https://{settings.allowed_hosts[0]}",
    ) as c:
        yield c
    limiter.reset()


async def _token(db: AsyncSession, role: str) -> dict[str, str]:
    user = make_user(role=role)
    db.add(user)
    await db.flush()
    _, plaintext = await ApiTokenCoreService.create_token(
        db, user.id, ApiTokenCreate(name=role, scopes=["*"])
    )
    return {"Authorization": f"Bearer {plaintext}"}


async def _failing_check(db: AsyncSession, *, kinds: list[CheckFailureKind | None]):
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(
        agent_id=agent.id, check_type="http", target="https://api.example.net/"
    )
    db.add(check)
    await db.flush()
    minute = utc_now().replace(second=0, microsecond=0) - timedelta(minutes=3)
    for i, kind in enumerate(kinds):
        db.add(
            make_check_result(
                check_id=check.id,
                agent_id=agent.id,
                timestamp=minute + timedelta(seconds=i),
                success=False,
                error=f"{TARGET_TEXT} #{i}",
                error_type=error_category(kind),
                error_kind=None if kind is None else kind.value,
            )
        )
    await db.flush()
    return check


@pytest.mark.integration
async def test_viewer_reads_kinds_through_the_admin_api(
    db: AsyncSession, client: AsyncClient
) -> None:
    check = await _failing_check(db, kinds=[CheckFailureKind.HTTP_STATUS] * 2)
    headers = await _token(db, "viewer")

    results = await client.get(f"{CHECKS}/{check.id}/results", headers=headers)
    history = await client.get(
        f"{CHECKS}/{check.id}/history", params={"hours": 1}, headers=headers
    )

    assert results.status_code == 200, results.text
    assert history.status_code == 200, history.text
    assert SECRET_PATH not in results.text
    assert SECRET_PATH not in history.text
    rows = api_body(results)["items"]
    assert {row["error"] for row in rows} == {"Unexpected HTTP status"}
    assert {row["error_kind"] for row in rows} == {"http_status"}
    assert {row["error_type"] for row in rows} == {"unknown_error"}
    points = [p for p in api_body(history)["points"] if p["error"]]
    assert {p["error"] for p in points} == {"Unexpected HTTP status"}


@pytest.mark.integration
async def test_control_an_editor_reads_the_error_whole(
    db: AsyncSession, client: AsyncClient
) -> None:
    check = await _failing_check(db, kinds=[CheckFailureKind.HTTP_STATUS])
    headers = await _token(db, "editor")

    results = await client.get(f"{CHECKS}/{check.id}/results", headers=headers)

    assert SECRET_PATH in results.text


@pytest.mark.integration
async def test_a_bucket_mixing_old_and_new_results_reads_masked_text(
    db: AsyncSession, client: AsyncClient
) -> None:
    """An older agent's result in the bucket: which error is whose is not known,
    so the bucket reads as the masked errors, as before kinds existed."""
    check = await _failing_check(db, kinds=[CheckFailureKind.HTTP_STATUS, None])
    headers = await _token(db, "viewer")

    history = await client.get(
        f"{CHECKS}/{check.id}/history", params={"hours": 1}, headers=headers
    )

    points = [p for p in api_body(history)["points"] if p["error"]]
    assert points
    assert all("Status code 403" in p["error"] for p in points)


@pytest.mark.integration
async def test_viewer_reads_kinds_in_the_check_panel(
    db: AsyncSession, client: AsyncClient
) -> None:
    check = await _failing_check(db, kinds=[CheckFailureKind.HTTP_STATUS] * 2)
    user = make_user(role="viewer")
    db.add(user)
    await db.flush()
    _, session = await AuthCoreService().create_session(db, user.id)
    client.cookies.set(settings.security.session_cookie_name, session)

    panel = await client.get(f"/check/{check.id}")

    assert panel.status_code == 200, panel.text
    assert "Unexpected HTTP status" in panel.text
    assert SECRET_PATH not in panel.text


def _report(**fields: object) -> CheckResultCreate:
    return CheckResultCreate(
        check_id=uuid4(),
        display_name="api",
        check_type="http",
        target="https://api.example.net/",
        timestamp=utc_now(),
        success=False,
        error="refused",
        **fields,
    )


@pytest.mark.unit
@pytest.mark.parametrize("kind", list(CheckFailureKind))
def test_a_report_takes_every_kind_the_agent_sends(kind: CheckFailureKind) -> None:
    result = _report(error_type=error_category(kind), error_kind=kind.value)
    assert result.error_kind == kind.value
    assert result.error_type == error_category(kind)


@pytest.mark.unit
def test_a_kind_this_server_does_not_know_is_kept_as_no_kind() -> None:
    """A later agent's kind: the result is stored, with its category, and no kind."""
    result = _report(error_type="connection_error", error_kind="a_later_kind")
    assert result.error_kind is None
    assert result.error_type is CheckErrorType.CONNECTION_ERROR


@pytest.mark.unit
@pytest.mark.parametrize("kind", list(CheckFailureKind))
def test_an_agents_category_is_one_every_release_takes(kind: CheckFailureKind) -> None:
    """The category the agent sends is one of the six an older server's report
    schema takes, so that server stores the result whole (it ignores the kind)."""
    category = error_category(kind)
    assert category is not None
    assert category.value in {
        "timeout_error",
        "connection_error",
        "database_error",
        "query_error",
        "authentication_error",
        "unknown_error",
    }


@pytest.mark.integration
async def test_a_report_stores_the_category_and_the_kind(db: AsyncSession) -> None:
    """`error_type` holds the category every release reads, `error_kind` the kind."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id, check_type="http", target="https://a.test/")
    db.add(check)
    await db.flush()
    report = AgentReportRequest(
        agent_id=agent.id,
        checks=[
            CheckResultCreate(
                check_id=check.id,
                display_name=check.display_name,
                check_type="http",
                target="https://a.test/",
                timestamp=utc_now(),
                success=False,
                error="refused",
                error_type="connection_error",
                error_kind="connection_refused",
            )
        ],
    )

    await CheckResultCoreService.process_agent_report(
        db, report, verified_key_hash=None
    )

    stored = (
        await db.execute(select(CheckResult).where(CheckResult.check_id == check.id))
    ).scalar_one()
    assert stored.error_type is CheckErrorType.CONNECTION_ERROR
    assert stored.error_kind == "connection_refused"
