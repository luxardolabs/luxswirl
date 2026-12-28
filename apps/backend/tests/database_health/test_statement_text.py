"""What of a statement's text is shown: its shape, and nothing it held.

pg_stat_statements puts `$1` for a constant of an ordinary statement and keeps every
literal of a utility one, a role's password among them.
"""

from __future__ import annotations

import time

import pytest
from app.core.statement_text import shown_statement

SECRET = "hunter2secret"


@pytest.mark.parametrize(
    "statement",
    [
        f"ALTER ROLE probe PASSWORD '{SECRET}'",
        f"ALTER ROLE probe PASSWORD E'\\'{SECRET}'",
        f"ALTER ROLE probe PASSWORD 'it''s {SECRET}'",
        f"ALTER ROLE probe PASSWORD U&'{SECRET}' UESCAPE '!'",
        f"ALTER ROLE probe PASSWORD $${SECRET}$$",
        f"ALTER ROLE probe PASSWORD $pw${SECRET} $$ {SECRET}$pw$",
        f"ALTER ROLE probe PASSWORD $\U0001f512${SECRET}$\U0001f512$",
        # A string left open, as a cut statement's last one is.
        f"ALTER ROLE probe PASSWORD '{SECRET}",
        f"DO $$ begin perform dblink('password={SECRET}'); end",
        f"DO $body$ {SECRET}",
        # Read one way where backslashes escape, another where they do not.
        f"SET x.y = 'a\\'; ALTER ROLE probe PASSWORD '{SECRET}'",
        f"SET x.y = 'a\\' {SECRET}'",
        # No string at all: a bare word, and a comment.
        f"SET my.token = {SECRET}",
        f'SET my.token = "{SECRET}"',
        f"/* password: {SECRET} */ SELECT 1",
        f"/* a /* nested */ {SECRET} */ SELECT 1",
        f"/* left open {SECRET}",
        f"SELECT 1 -- it's {SECRET}",
        # A quote in a comment or a name opens no string.
        f"SELECT 1 -- it's\n; ALTER ROLE probe PASSWORD '{SECRET}'",
        f"ALTER ROLE \"it's\" PASSWORD '{SECRET}'",
        f"ALTER ROLE a$b$ PASSWORD '{SECRET}' VALID UNTIL '$b$'",
        f"COPY t FROM PROGRAM 'curl https://u:{SECRET}@host/'",
        f"CREATE SUBSCRIPTION s CONNECTION 'host=h password={SECRET}' PUBLICATION p",
        f'COMMENT ON TABLE "https://u:{SECRET}@host/" IS NULL',
    ],
)
def test_nothing_a_statement_held_is_shown(statement: str) -> None:
    assert SECRET not in shown_statement(statement)


def test_the_statement_itself_is_shown() -> None:
    assert (
        shown_statement(
            "SELECT checks.id,\n    checks.display_name\nFROM checks "
            "WHERE checks.agent_id = $1::UUID AND a$b$ = $2 -- why\n LIMIT $3"
        )
        == "SELECT checks.id, checks.display_name FROM checks "
        "WHERE checks.agent_id = $1::UUID AND a$b$ = $2 LIMIT $3"
    )
    assert (
        shown_statement("ALTER ROLE \"it's\" PASSWORD 'x' VALID UNTIL 'y'")
        == "ALTER ROLE \"it's\" PASSWORD '***' VALID UNTIL '***'"
    )
    assert shown_statement("") == ""


def test_a_placeholder_is_no_secret() -> None:
    """The app's own statements name columns such as `token_hash`, and hold no value."""
    statement = (
        "UPDATE notification_providers SET provider = $1, secret=$2 "
        "WHERE api_key = $3 AND token_hash = $4 AND name = $5"
    )
    assert shown_statement(statement) == statement


@pytest.mark.parametrize(
    "statement",
    [
        "'" * 20_000,
        "$" * 20_000,
        "/*" * 10_000,
        "$a" * 10_000,
        'E"' * 10_000,
        "\\'" * 9_999,
    ],
)
def test_a_hostile_statement_is_read_in_no_time(statement: str) -> None:
    started = time.perf_counter()
    shown_statement(statement)
    assert time.perf_counter() - started < 1
