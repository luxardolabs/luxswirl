"""A form field's own limits are no narrower than the server's rule for it.

A browser refuses to send a form whose field breaks its `pattern`, `min`, `max`,
`step` or `maxlength`, so a limit narrower than the server's keeps a value the server
takes, or already stores, from ever being saved.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import get_origin

import pytest
from _paths import BACKEND_ROOT
from app.schemas.agent_schema import AgentUpdate
from app.schemas.alert_schema import AlertUpdate
from app.schemas.alert_trigger_config_schema import (
    SilenceConfig,
    StatusChangeConfig,
    ThresholdConfig,
)
from app.schemas.api_token_schema import ApiTokenCreate
from app.schemas.check_schema import BulkCheckCreateRequest, CheckUpdate
from app.schemas.heartbeat_group_schema import HeartbeatGroupUpdate
from app.schemas.heartbeat_schema import HeartbeatSchedule, HeartbeatUpdate
from app.schemas.job_schema import JobCreate
from app.schemas.maintenance_window_schema import MaintenanceWindowCreate
from app.schemas.notification_provider_schema import NotificationProviderUpdate
from app.schemas.outside_watch_schema import OutsideWatchUpdate
from app.schemas.platform_alert_schema import PlatformAlertUpdate
from app.schemas.shared_script_schema import SharedScriptCreate
from app.schemas.status_page_schema import StatusPageUpdate
from app.schemas.stored_secret_schema import StoredSecretCreate
from app.schemas.summary_report_schema import SummaryReportCreate
from app.schemas.user_schema import UserCreate
from app.shared.jobs.network_scan import NetworkScanJob
from pydantic import BaseModel, ValidationError

pytestmark = pytest.mark.unit

_TEMPLATES = BACKEND_ROOT / "templates"
# A field, and an agent's own figure (macros/agents.html), which is one with its name second.
_INPUT = re.compile(r"\{\{\s*(?:input\(|agent_number\(agent,)(.*?)\)\s*\}\}", re.DOTALL)
# A form a script draws holds its fields as HTML.
_SCRIPTS = BACKEND_ROOT / "static/js"
_DRAWN = re.compile(r"<input\b[^>]*>")
# As a parameter (`max=300`) or under `attrs` (`{'maxlength': 64}`).
_LIMIT = re.compile(
    r"\b(min|max|step|maxlength|pattern)(?:['\"]\s*:\s*|=)[\"']?([^\"',) }]+)"
)

# The server's rule for each field that names a limit, by its form name. A name used
# by two forms is held to the same rule in both, but for `name`, which each form has.
_CHECK = {
    "interval": "interval_seconds",
    "timeout": "timeout_seconds",
}
_RULES: dict[str, tuple[type[BaseModel], str]] = {
    "max_heartbeats": (HeartbeatGroupUpdate, "max_heartbeats"),
    **{name: (CheckUpdate, field) for name, field in _CHECK.items()},
    **{
        name: (CheckUpdate, name)
        for name in (
            "timeout_seconds",
            "retry_attempts",
            "retry_interval_seconds",
            "resend_notification_after",
            "latency_warn_ms",
            "latency_fail_ms",
            "port",
            "expected_status",
        )
    },
    **{
        name: (AgentUpdate, name)
        for name in (
            "heartbeat_interval",
            "check_sync_interval",
            "report_interval",
            "report_batch_size",
            "report_process_interval",
            "report_max_files_per_batch",
            "report_max_queue_size",
            "report_backpressure_threshold",
            "max_concurrent_checks",
            "watchdog_interval",
            "watchdog_stall_threshold",
        )
    },
    "priority": (JobCreate, "priority"),
    "trigger_consecutive_failures": (StatusChangeConfig, "consecutive_failures"),
    "trigger_threshold_value": (ThresholdConfig, "value"),
    "trigger_missed_intervals": (SilenceConfig, "missed_intervals"),
    "resend_interval_minutes": (AlertUpdate, "resend_interval_minutes"),
    "max_resends": (AlertUpdate, "max_resends"),
    "url": (OutsideWatchUpdate, "url"),
    "cron_line": (HeartbeatSchedule, "lines"),
    "public_text": (MaintenanceWindowCreate, "public_text"),
    "duration": (MaintenanceWindowCreate, "duration_minutes"),
    "month_day": (SummaryReportCreate, "month_day"),
    "rate_limit_count": (NotificationProviderUpdate, "rate_limit_count"),
    "rate_limit_window_minutes": (
        NotificationProviderUpdate,
        "rate_limit_window_minutes",
    ),
    "interval_minutes": (OutsideWatchUpdate, "interval_minutes"),
    # Typed in minutes at the least, and 1 minute is what the server takes.
    "max_run": (HeartbeatUpdate, "max_run_seconds"),
    "bulk_item_name": (BulkCheckCreateRequest, "display_name"),
}
_PARTIALS = "web/partials"
_NAMES: dict[str, tuple[type[BaseModel], str]] = {
    f"{_PARTIALS}/{form}": (schema, "name")
    for form, schema in (
        ("panels/alerting/platform_alert_panel.html", PlatformAlertUpdate),
        ("panels/heartbeats/heartbeat_group_form_panel.html", HeartbeatGroupUpdate),
        ("panels/maintenance/window_form_panel.html", MaintenanceWindowCreate),
        ("panels/summary_reports/report_form_panel.html", SummaryReportCreate),
        ("profile/api_tokens.html", ApiTokenCreate),
        ("settings/scripts/script_form_panel.html", SharedScriptCreate),
        ("settings/secrets/secret_form_panel.html", StoredSecretCreate),
    )
}
_SCAN = f"{_PARTIALS}/job_create_form.html"


def _rule(path: Path | str, name: str) -> tuple[type[BaseModel], str] | None:
    return _NAMES.get(str(path)) if name == "name" else _RULES.get(name)


def _fields() -> Iterator[tuple[Path, str, dict[str, str]]]:
    """Each `input(...)` with a limit written in a template, and each field a script
    draws: its file, its name and its limits. One that takes a limit from the server's own rule writes none."""
    for path in sorted(_TEMPLATES.rglob("*.html")):
        for call in _INPUT.findall(path.read_text()):
            limits = dict(_LIMIT.findall(call))
            named = re.search(r"(?:^\s*|name=)['\"]([\w-]+)['\"]", call)
            limits = {k: v for k, v in limits.items() if "_value" not in v}
            if "type='number'" in call:  # the library's own step, where none is given
                limits.setdefault("step", "any")
            # A length of time has one shape, whose shortest is the longest run's.
            name = "max_run" if "span.name" in call else named and named[1]
            if limits and name and "field." not in call:
                yield path.relative_to(_TEMPLATES), name, limits
    for path in sorted(_SCRIPTS.glob("*.js")):
        for tag in _DRAWN.findall(path.read_text()):
            # A number field with no limit written has the browser's own step, 1.
            limits = dict(_LIMIT.findall(tag))
            named = re.search(r'\bname="([\w-]+)"', tag)
            if named and (limits or 'type="number"' in tag):
                yield path.relative_to(_SCRIPTS), named[1], limits


def _pattern(template: str) -> str:
    source = (_TEMPLATES / "web/partials" / template).read_text()
    (found,) = re.findall(r"""'pattern': (['"])(.*?)\1""", source)
    found = found[1].replace(r"\\", "\\")  # as Jinja reads the string it is written in
    # Python's `re` has no \p classes: `\w` is those letters and digits, and `_`.
    return (
        found.replace(r"[\p{L}\p{N}]", r"[^\W_]").replace(r"[\p{L}\p{N}_\-]", r"[\w\-]")
    ).strip()


def _takes(schema: type[BaseModel], field: str, value: object) -> bool:
    if get_origin(schema.model_fields[field].annotation) is list:
        value = [value]
    try:
        schema.model_validate({field: value})
    except ValidationError as error:
        return not any(e["loc"][:1] == (field,) for e in error.errors())
    return True


def test_every_limit_written_in_a_form_has_its_server_rule_here() -> None:
    fields = {(str(path), name) for path, name, _ in _fields()}
    known = {name for _, name in fields if name in _RULES}
    unknown = {
        (path, name)
        for path, name in fields
        if _rule(path, name) is None and (path, name) != (_SCAN, "max_concurrent")
    }

    assert unknown == {
        # Its limits are the setting's own rule.
        ("web/partials/settings/setting_card.html", "value"),
        ("web/partials/settings/user_create_panel.html", "username"),
        ("web/partials/status_page_form.html", "slug"),
    }
    assert known == set(_RULES)
    assert {path for path, name in fields if name == "name"} == set(_NAMES)


def test_no_number_the_server_takes_is_refused_by_the_form() -> None:
    narrower = []
    for path, name, limits in _fields():
        rule = _rule(path, name)
        if rule is None or str(path) == _SCAN:
            continue
        schema, field = rule
        beyond = []
        if "min" in limits:
            beyond.append(
                float(limits["min"]) - (0.01 if limits["min"] == "0.1" else 1)
            )
        if "max" in limits:
            beyond.append(
                float(limits["max"]) + (0.01 if limits["max"] == "1.0" else 1)
            )
        if "maxlength" in limits:
            beyond.append("n" * (int(limits["maxlength"]) + 1))
        elif schema.model_fields[field].annotation in (float, float | None):
            assert limits.get("step") == "any", (str(path), name)
        narrower += [
            (str(path), name, value) for value in beyond if _takes(schema, field, value)
        ]

    assert narrower == []


def test_a_scans_limits_are_its_jobs() -> None:
    fields = NetworkScanJob.params_schema.model_json_schema()["properties"]
    seen = {name: limits for path, name, limits in _fields() if str(path) == _SCAN}

    for form, param in (("timeout", "timeout"), ("max_concurrent", "max_concurrent")):
        assert int(seen[form]["min"]) <= fields[param]["minimum"]
        assert int(seen[form]["max"]) >= fields[param]["maximum"]


SLUGS = [
    "plain",
    "My-Page",
    "-a-",
    "7",
]
NO_SLUGS = [
    "caf\u00e9-\u00e9tat",
    "\u5317\u4eac_1",
    "\u0663",
    "a b",
    "a.b",
    "a/b",
    "--",
    "_",
    "caf\u0065\u0301",
]


@pytest.mark.parametrize("slug", [*SLUGS, *NO_SLUGS])
def test_a_slug_is_taken_by_its_form_as_by_the_server(slug: str) -> None:
    taken = _takes(StatusPageUpdate, "slug", slug)

    assert taken is (slug in SLUGS)
    pattern = _pattern("status_page_form.html")
    assert (re.fullmatch(pattern, slug) is not None) is taken


@pytest.mark.parametrize(
    "name", ["john.doe", "john_doe-2", "J.D", "a b", "caf\u00e9", "a@b"]
)
def test_a_username_is_taken_by_its_form_as_by_the_server(name: str) -> None:
    pattern = _pattern("settings/user_create_panel.html")

    assert (re.fullmatch(pattern, name) is not None) is _takes(
        UserCreate, "username", name
    )
