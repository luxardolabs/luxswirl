"""What a span may carry (`app.shared.tracing`), and how a trace is named."""

from __future__ import annotations

from typing import Any

import pytest
from app.shared.tracing import (
    TRACEPARENT_LENGTH,
    exported_attributes,
    span_context,
    statement_shape,
    traceparent_of,
)

pytestmark = pytest.mark.unit

PLANT = "pl4nted"


@pytest.mark.parametrize(
    ("statement", "left"),
    [
        ("SELECT a FROM t WHERE id = $1", "SELECT a FROM t WHERE id = $1"),
        ("SELECT 'pl4nted'", "SELECT '?'"),
        ("SELECT 'it''s pl4nted', b", "SELECT '?', b"),
        # A backslash is itself in a plain text, and escapes in an E'' one.
        (r"SELECT '\', 'pl4nted'", "SELECT '?', '?'"),
        (r"SELECT E'\'pl4nted', c", "SELECT '?', c"),
        (r"SELECT e'a\\', 'pl4nted'", "SELECT '?', '?'"),
        ("SELECT $$pl4nted$$, d", "SELECT '?', d"),
        ("SELECT $q$ $$ pl4nted $q$, d", "SELECT '?', d"),
        ("SELECT \"it's\", 'pl4nted'", "SELECT \"it's\", '?'"),
        ("SELECT 1 -- pl4nted 'x\n, 'pl4nted'", "SELECT ? \n, '?'"),
        ("SELECT /* ' pl4nted */ 'pl4nted'", "SELECT  '?'"),
        ("SELECT 'pl4nted", "SELECT '?'"),
        (
            "SELECT 41, 4.1e-3, 0x4F FROM check_results_5min",
            "SELECT ?, ?, ? FROM check_results_5min",
        ),
        ("SET LOCAL statement_timeout = 5000", "SET LOCAL statement_timeout = ?"),
    ],
)
def test_a_statement_keeps_no_value(statement: str, left: str) -> None:
    assert statement_shape(statement) == left


def test_only_what_is_listed_leaves() -> None:
    given: dict[str, Any] = {
        "http.request.header.authorization": f"Bearer {PLANT}",
        "http.user_agent": PLANT,
        "user_agent.original": PLANT,
        "http.target": f"/{PLANT}",
        "url.path": f"/{PLANT}",
        "url.query": f"{PLANT}=REDACTED",
        "client.address": "203.0.113.9",
        "net.peer.ip": "203.0.113.9",
        "db.user": PLANT,
        "db.statement.parameters": f"('{PLANT}',)",
        "db.query.parameter.0": PLANT,
        "messaging.message.body": PLANT,
        PLANT: 1,
    }
    assert exported_attributes(given) == {}


@pytest.mark.parametrize(
    ("key", "value", "kept"),
    [
        (
            "url.full",
            f"https://u:{PLANT}@h.test:8443/{PLANT}?{PLANT}=1",
            None,
        ),
        ("server.address", "hooks.example.test", None),
        ("net.peer.name", "hooks.example.test", None),
        (
            "http.route",
            "/api/v1/admin/checks/{check_id}",
            "/api/v1/admin/checks/{check_id}",
        ),
        ("http.route", f"/x?{PLANT}", None),
        ("http.request.method", PLANT.upper(), None),
        ("check.id", PLANT, None),
        (
            "check.id",
            "0198c0de-0000-7000-8000-000000000001",
            "0198c0de-0000-7000-8000-000000000001",
        ),
        ("check.name", "Shop password=hunter2", "Shop password=***"),
        ("error.type", "asyncpg.exceptions.DataError", "asyncpg.exceptions.DataError"),
        ("error.type", "503", "503"),
        ("error.type", f"refused by {PLANT}", None),
        ("exception.message", f"could not reach {PLANT}", None),
        ("status.description", f"ValueError: {PLANT}", None),
        ("status.description", "timeout", "timeout"),
        ("check.success", False, False),
        ("report.results", PLANT, None),
        ("db.system", "postgresql", "postgresql"),
    ],
)
def test_a_value_leaves_in_its_shape_or_not_at_all(
    key: str, value: Any, kept: Any
) -> None:
    assert exported_attributes({key: value}) == ({} if kept is None else {key: kept})


def test_the_databases_address_is_told_and_no_requests_is() -> None:
    address = {"net.peer.name": "timescaledb", "net.peer.port": 5432}
    assert exported_attributes({"db.system": "postgresql", **address}) == {
        "db.system": "postgresql",
        **address,
    }
    assert exported_attributes({"http.method": "POST", **address}) == {
        "http.method": "POST"
    }


def test_a_stack_names_no_code_made_at_run_time() -> None:
    """A check's script is such code: its writer named its functions."""
    stack = "\n".join(
        [
            "ValueError",
            '  File "/app/app/checks/synthetic.py", line 10, in run',
            f'  File "<string>", line 2, in {PLANT}',
            f'  File "<{PLANT}>", line 2, in login',
        ]
    )
    [left] = exported_attributes({"exception.stacktrace": stack}).values()
    assert left == "\n".join(stack.split("\n")[:2])


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ("ValueError", True),
        ("caused by: asyncpg.exceptions.DataError", True),
        ("in group: TimeoutError", True),
        (PLANT, False),
        (f"during handling of: {PLANT}", False),
        (f"app.checks.synthetic.run.<locals>.{PLANT}", False),
        (f"__main__.{PLANT}", False),
        (f"ValueError: {PLANT}", False),
        (f"caused by: could not reach {PLANT}", False),
    ],
)
def test_a_stack_names_no_type_a_script_made(line: str, kept: bool) -> None:
    left = exported_attributes({"exception.stacktrace": f"ValueError\n{line}"})
    assert left == {
        "exception.stacktrace": f"ValueError\n{line}" if kept else "ValueError"
    }
    assert (PLANT in str(exported_attributes({"exception.type": line}))) is False


def test_a_place_in_a_trace_reads_back() -> None:
    text = f"00-{'a' * 32}-{'b' * 16}-01"
    assert len(text) == TRACEPARENT_LENGTH
    context = span_context(text)
    assert context is not None
    assert context.is_remote
    assert traceparent_of(context) == text


@pytest.mark.parametrize(
    "text",
    [
        "",
        None,
        1,
        ["x"],
        f"00-{'0' * 32}-{'b' * 16}-01",
        f"00-{'a' * 32}-{'0' * 16}-01",
        f"01-{'a' * 32}-{'b' * 16}-01",
        f"00-{'A' * 32}-{'b' * 16}-01",
        f"00-{'a' * 32}-{'b' * 16}-01\n",
        f"00-{'a' * 32}-{'b' * 16}-01-x",
        f"00-{'٣' * 32}-{'b' * 16}-01",
    ],
)
def test_anything_else_names_none(text: object) -> None:
    assert span_context(text) is None
