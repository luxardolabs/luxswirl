"""What of a statement's text is shown: its shape, and nothing it held.

PostgreSQL puts `$1` for a constant of a statement it plans, and keeps the text of every
other command as it was typed, a role's password among them.
"""

from __future__ import annotations

import time

import pytest
from app.core.statement_text import OTHER_COMMAND, shown_statement

SECRET = "hunter2secret"

# Statements PostgreSQL plans, whose text is shown.
PLANNED = [
    f"SELECT '{SECRET}'",
    f"SELECT E'\\'{SECRET}'",
    f"SELECT 'it''s {SECRET}'",
    f"SELECT U&'{SECRET}' UESCAPE '!'",
    f"SELECT $${SECRET}$$",
    f"SELECT $pw${SECRET} $$ {SECRET}$pw$",
    f"SELECT $\U0001f512${SECRET}$\U0001f512$",
    # A string left open, as a cut statement's last one is.
    f"SELECT '{SECRET}",
    f"SELECT $body$ {SECRET}",
    # Read one way where backslashes escape, another where they do not.
    f"SELECT 'a\\', '{SECRET}'",
    f"SELECT E'a\\''\n'b\\'{SECRET}'",
    f"/* password: {SECRET} */ SELECT 1",
    f"/* a /* nested */ {SECRET} */ SELECT 1",
    f"SELECT 1 -- it's {SECRET}",
    # A quote in a comment or a name opens no string, and either line end ends a comment.
    f"SELECT 1 -- it's\n, '{SECRET}'",
    f"SELECT 1 -- a comment\r, 'x\n{SECRET}'",
    f"SELECT \"it's\", '{SECRET}'",
    f"SELECT a$b$, '{SECRET}', '$b$'",
    f'SELECT 1 AS "https://u:{SECRET}@host/"',
]
# Every other command, in the forms its grammar takes a value in, and what is shown of it.
COMMANDS = {
    f"ALTER ROLE probe PASSWORD '{SECRET}'": "ALTER ROLE",
    f"alter role x SET my.jwt_secret TO {SECRET}": "ALTER ROLE",
    f"SET my.token TO {SECRET}": "SET",
    f'SET my.token TO "{SECRET}"': "SET",
    f"SET LOCAL my.token = {SECRET}": "SET",
    f"CREATE ROLE probe -- a comment\rPASSWORD 'x\n{SECRET}'": "CREATE ROLE",
    f"DO -- a comment\r$$ {SECRET} $$": "DO",
    f"CREATE OR REPLACE FUNCTION {SECRET}() RETURNS int": "CREATE FUNCTION",
    f"CREATE UNIQUE INDEX CONCURRENTLY {SECRET} ON t (a)": "CREATE INDEX",
    f"CREATE TEMP TABLE t AS SELECT '{SECRET}'": "CREATE TABLE",
    f"DROP MATERIALIZED VIEW {SECRET}": "DROP MATERIALIZED VIEW",
    f"ALTER {SECRET} x": "ALTER",
    # One that holds another statement.
    f"EXPLAIN SELECT '{SECRET}'": "EXPLAIN",
    f"PREPARE {SECRET} AS SELECT 1": "PREPARE",
    f"EXECUTE p({SECRET})": "EXECUTE",
    f"DECLARE c CURSOR FOR SELECT '{SECRET}'": "DECLARE",
    f"COPY (SELECT '{SECRET}') TO STDOUT": "COPY",
    # What stands before the first word makes it no other command.
    f"/* SELECT */ SET my.token TO {SECRET}": "SET",
    f"/* a /* b */ SELECT */ SET my.token TO {SECRET}": "SET",
    f"-- SELECT\rSET my.token TO {SECRET}": "SET",
    f"-- SELECT\n\f\v\tSET/**/my.token TO {SECRET}": "SET",
    f"selecta my.token TO {SECRET}": OTHER_COMMAND,
    f"SELECT$ my.token TO {SECRET}": OTHER_COMMAND,
    f'"SELECT" my.token TO {SECRET}': OTHER_COMMAND,
    # No space to PostgreSQL, but a letter.
    f"\u00a0SELECT my.token TO {SECRET}": OTHER_COMMAND,
    f"/* left open SELECT {SECRET}": OTHER_COMMAND,
    f"{SECRET} x": OTHER_COMMAND,
}


@pytest.mark.parametrize("statement", [*PLANNED, *COMMANDS])
def test_nothing_a_statement_held_is_shown(statement: str) -> None:
    assert SECRET not in shown_statement(statement)


@pytest.mark.parametrize(("statement", "command"), COMMANDS.items())
def test_a_command_is_named_and_no_word_of_it_repeated(
    statement: str, command: str
) -> None:
    assert shown_statement(statement) == command


def test_a_planned_statement_is_shown() -> None:
    assert (
        shown_statement(
            "SELECT checks.id,\n    checks.display_name\nFROM checks "
            "WHERE checks.agent_id = $1::UUID AND a$b$ = $2 -- why\n LIMIT $3"
        )
        == "SELECT checks.id, checks.display_name FROM checks "
        "WHERE checks.agent_id = $1::UUID AND a$b$ = $2 LIMIT $3"
    )
    for statement in (
        "(SELECT $1) UNION (TABLE checks)",
        "with w AS (SELECT $1) DELETE FROM checks",
        "values ($1)",
        "MERGE INTO t USING s ON t.a = s.a WHEN MATCHED THEN DELETE",
    ):
        assert shown_statement(f"/* why */ {statement}") == statement
    assert shown_statement("") == OTHER_COMMAND


@pytest.mark.parametrize(
    "number",
    ["4111222233334444", "41112222.3333", "4111_2222", "4111e+22", "0x4111", ".4111"],
)
def test_no_number_is_shown(number: str) -> None:
    """A statement that ran while the figures were dropped is kept as it was typed."""
    shown = shown_statement(f"SELECT a1 FROM t2 WHERE pin = {number} AND b = $12")
    assert "4111" not in shown
    assert "22" not in shown
    assert "a1 FROM t2" in shown
    assert shown.endswith("AND b = $12")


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
        "/**/" * 5_000,
        "(" * 20_000,
        "1e" * 10_000,
        "$a" * 10_000,
        'E"' * 10_000,
        "\\'" * 9_999,
    ],
)
def test_a_hostile_statement_is_read_in_no_time(statement: str) -> None:
    started = time.perf_counter()
    shown_statement(statement)
    shown_statement(f"SELECT {statement}")
    assert time.perf_counter() - started < 1
