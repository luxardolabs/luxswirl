"""What the jobs page, a job's form and its panel offer to whom, and what they post."""

from __future__ import annotations

import json
from html.parser import HTMLParser
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from app.models.job_model import Job
from app.web.templates import templates
from fixtures.factories import make_agent
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

SCAN = {"subnet": "192.168.7.0/28", "timeout": 10, "max_concurrent": 10, "ports": [80]}
FOUND = {
    "discovered_hosts": [
        {"ip": "192.168.7.10", "hostname": None, "open_ports": [22, 80, 1883, 5432]}
    ]
}
SETTINGS = {"interval", "timeout", "retry_attempts", "agent_id", "tags"}
WEB = SETTINGS | {"expected_status", "verify_ssl"}


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, dict[str, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found.append((tag, {name: value or "" for name, value in attrs}))


def _tags(markup: str, *names: str) -> list[dict[str, str]]:
    reader = _Tags()
    reader.feed(markup)
    return [attrs for tag, attrs in reader.found if tag in names]


def _fields(markup: str) -> dict[str, dict[str, str]]:
    found = _tags(markup, "input", "select", "textarea")
    return {each["name"]: each for each in found if each.get("name")}


def _included(button: dict[str, str]) -> set[str]:
    return {part[7:-2] for part in button["hx-include"].split(",")}


async def _job(db: AsyncSession, **given: Any) -> Job:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    job = Job(
        **{
            "job_type": "network_scan",
            "status": "completed",
            "priority": 0,
            "agent_id": agent.id,
            "params": SCAN,
            **given,
        }
    )
    db.add(job)
    await db.flush()
    return job


@pytest.mark.integration
@pytest.mark.parametrize("status", ["pending", "assigned", "running", "failed"])
@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_a_job_is_cancelled_and_deleted_by_who_may_while_it_can_be(
    db: AsyncSession, role: str, status: str
) -> None:
    job = await _job(db, status=status)
    async with web_client_as(db, role) as client:
        pages = [
            (await client.get("/jobs")).text,
            (await client.get(f"/jobs/{job.id}/detail")).text,
        ]
    wanted = set()
    if role == "editor":
        wanted.add(("DELETE", f"/jobs/{job.id}"))
        if status != "failed":
            wanted.add(("POST", f"/jobs/{job.id}/cancel"))
    for page in pages:
        offered = {
            (each["data-ajax-method"], each["data-ajax-url"])
            for each in _tags(page, "button")
            if "data-ajax-url" in each
        }
        assert offered == wanted
    assert ("New Job" in pages[0]) is (role == "editor")


@pytest.mark.integration
async def test_a_click_on_a_rows_buttons_does_not_open_its_panel_over_them(
    db: AsyncSession,
) -> None:
    """Cancel and Delete take two clicks, and a panel would lie between them."""
    await _job(db)
    async with web_client_as(db, "editor") as client:
        page = (await client.get("/jobs")).text
    row = next(each for each in _tags(page, "tr") if "hx-get" in each)
    assert row["hx-trigger"] == "click[!target.closest('[data-stop-propagation]')]"
    assert any("data-stop-propagation" in each for each in _tags(page, "td"))


@pytest.mark.integration
@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_a_scans_buttons_post_the_settings_beside_them(
    db: AsyncSession, role: str
) -> None:
    job = await _job(db, result=FOUND)
    async with web_client_as(db, role) as client:
        panel = (await client.get(f"/jobs/{job.id}/detail")).text
    makes = {
        each["hx-post"].rpartition("/")[2]: each
        for each in _tags(panel, "button")
        if "hx-post" in each and "data-quick-check" not in each
    }
    quick = [each for each in _tags(panel, "button") if "data-quick-check" in each]
    values = [each["hx-vals"] for each in _tags(panel, "span") if "hx-vals" in each]
    assert len(values) == len(quick)
    if role == "viewer":
        assert not makes
        assert not quick
        assert not _fields(panel)
        return

    assert {path: _included(each) for path, each in makes.items()} == {
        "bulk-ping": SETTINGS,
        "bulk-web": WEB,
        "bulk-ssh": SETTINGS,
        "bulk-database": SETTINGS,
        "bulk-tcp": SETTINGS,
    }
    assert all(_included(each) == WEB for each in quick)
    assert [json.loads(each)["check_type"] for each in values] == [
        "tcp",
        "http",
        "tcp",
        "tcp",
        "ping",
    ]
    # The field a tag is typed in has no name, so half a tag is never posted.
    assert set(_fields(panel)) == WEB
    assert _fields(panel)["tags"]["type"] == "hidden"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("job_type", "own"),
    [
        ("network_scan", {"subnet", "ports", "timeout", "max_concurrent"}),
        ("network_discover", set()),
    ],
)
async def test_a_jobs_form_has_its_types_fields_and_takes_whole_numbers(
    db: AsyncSession, job_type: str, own: set[str]
) -> None:
    async with web_client_as(db, "editor") as client:
        form = (await client.get(f"/jobs/create-form?job_type={job_type}")).text
    fields = _fields(form)
    assert set(fields) == {"job_type", "agent_id", "priority"} | own
    for field in fields.values():
        if field.get("type") == "number":
            assert field["step"] == "1"
            assert field["min"]
            assert field["max"]
    assert "data-priority-slider" in fields["priority"]


def _form(**schema: Any) -> str:
    """The form of a type with one field, `each`, of this schema."""
    return templates.env.get_template("partials/job_create_form.html").render(
        create_url="/jobs/create",
        create_form_url="/jobs/create-form",
        agents=[SimpleNamespace(id=uuid4(), agent_name="a", hostname=None)],
        prefill_job_type="other",
        prefill_agent_id=None,
        prefill_priority=0,
        prefill_params={},
        selected_job_type=SimpleNamespace(
            display_name="Other",
            display_description="",
            timeout_seconds=5,
            requires_agent=True,
            properties={"each": schema},
        ),
        selected_job_fields=[("each", schema, False, None)],
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("schema", "drawn"),
    [
        ({"type": "boolean", "default": True}, {"type": "checkbox", "value": "on"}),
        ({"type": "integer", "default": 0}, {"type": "number", "value": "0"}),
        ({"type": "array", "default": [1, 2]}, {"type": "text", "value": "1,2"}),
        ({"type": "string", "examples": ["x"]}, {"type": "text", "placeholder": "x"}),
        ({"anyOf": []}, {"type": "text", "value": ""}),
    ],
)
def test_a_field_is_drawn_by_the_kind_its_schema_names(
    schema: dict[str, Any], drawn: dict[str, str]
) -> None:
    field = _fields(_form(**schema))["each"]
    assert drawn.items() <= field.items()
    assert ("checked" in field) is (schema.get("default") is True)
