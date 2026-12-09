"""A search term as a LIKE pattern that matches the term's own characters.

In LIKE and ILIKE, `%` and `_` are wildcards and a backslash escapes the next
character, so a term holding any of them would match other text, or miss itself.
`contains_pattern` escapes them; pass `escape=LIKE_ESCAPE` with the pattern, so the
escape character is stated, not left to the database's default.
"""

LIKE_ESCAPE = "\\"


def contains_pattern(search: str) -> str:
    """The pattern matching any text that contains `search` as typed."""
    escaped = (
        search.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
        .replace("%", f"{LIKE_ESCAPE}%")
        .replace("_", f"{LIKE_ESCAPE}_")
    )
    return f"%{escaped}%"
