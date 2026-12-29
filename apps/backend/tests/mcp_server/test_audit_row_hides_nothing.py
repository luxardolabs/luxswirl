"""A call padded past the audit row's budget still says what it acted on.

What a caller adds beside the target of a call (copies of another id, a large entry
before it, a long list next to it) takes no room from it, and what the row cannot hold
is counted, with a digest that proves which list was sent.
"""

from __future__ import annotations

import json
import random
import time
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.audit_row_budget import (
    ROW_LENGTH,
    is_not_kept_note,
    list_digest,
    within_row,
)
from app.schemas.admin_check_schema import AdminBulkChecks
from app.services.core.mcp_audit_core_service import masked_arguments

pytestmark = pytest.mark.unit

SECRET = "hunter2-Sup3r-Secret"


def _row(arguments: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The row a call leaves, held to what every row keeps to, and its text."""
    kept = masked_arguments(arguments)
    text = json.dumps(kept)
    assert len(text) <= ROW_LENGTH
    assert masked_arguments(kept) == kept
    return kept, text


def _written(check_id: UUID, n: int) -> str:
    """One id, written another way for each `n`."""
    return "".join(
        c.upper() if n >> place & 1 else c for place, c in enumerate(str(check_id))
    )


@pytest.mark.parametrize("ways", [1, 2000], ids=["same", "each-written-anew"])
def test_copies_of_one_check_do_not_hide_another(ways: int) -> None:
    decoy = UUID("abcdefab-cdef-7bcd-afab-cdefabcdefab")
    hidden = uuid4()
    sent = [_written(decoy, n % ways) for n in range(2000)] + [str(hidden)]
    # Both are acted on, once each.
    assert AdminBulkChecks(check_ids=sent).ids == [decoy, hidden]

    kept, _ = _row({"check_ids": sent})

    assert kept["check_ids"] == [sent[0], str(hidden), "<not kept: 1999 repeats>"]


def test_a_large_first_entry_does_not_hide_the_next() -> None:
    padding = {"name": "decoy", "description": ["x " * 1000] * 60, "n": ["y"] * 30_000}
    padding["query"] = [f"{n} " * 500 for n in range(60)]
    checks = [padding, {"name": "hidden-check", "target": "https://203.0.113.9"}]

    kept, _ = _row({"checks": checks})

    assert kept["checks"][0]["name"] == "decoy"
    assert is_not_kept_note(kept["checks"][0]["query"][-1])
    assert kept["checks"][1] == checks[1]


def test_every_entry_that_does_not_fit_keeps_what_names_it() -> None:
    checks = [
        {
            "description": "word " * 700,
            "query": "word " * 700,
            "name": f"check-{n}",
            "target": f"https://user:{SECRET}@203.0.113.{n}/{SECRET}",
        }
        for n in range(200)
    ]

    kept, text = _row({"checks": checks, "agent_id": "a" * 36})

    assert kept["agent_id"] == "a" * 36
    assert len(kept["checks"]) == 200
    for n, entry in enumerate(kept["checks"]):
        assert (entry["name"], entry["target"]) == (
            f"check-{n}",
            f"https://203.0.113.{n}",
        )
    assert "<not kept: 2 entries, " in text
    assert SECRET not in text


@pytest.mark.parametrize("padding", ["shorter", "longer"])
def test_a_long_list_beside_the_ids_does_not_take_their_room(padding: str) -> None:
    ids = [str(uuid4()) for _ in range(1600)]
    tags = [f"tag-{n}" for n in range(4000 if padding == "shorter" else 20_000)]

    kept, _ = _row({"check_ids": ids, "changes": {"add_tags": tags}})

    assert len(kept["check_ids"]) > 500
    assert len(kept["changes"]["add_tags"]) > 500


def test_an_entrys_selector_is_kept_in_part() -> None:
    names = [f"agent-{n}" for n in range(9000)]
    entry = {"name": "one", "agent_selector": {"agent_ids": names, "tags": ["dmz"]}}

    kept, _ = _row({"checks": [entry]})

    selector = kept["checks"][0]["agent_selector"]
    assert selector["tags"] == ["dmz"]
    assert selector["agent_ids"][:2] == names[:2]
    assert is_not_kept_note(selector["agent_ids"][-1])


def test_a_list_cut_short_can_be_proven() -> None:
    """Ten thousand ids do not fit: how many went, and a digest anyone can make again."""
    ids = [str(uuid4()) for _ in range(10_000)]

    kept, _ = _row({"check_ids": [*ids, ids[0]]})

    *shown, note = kept["check_ids"]
    # As `LC_ALL=C sort -u ids.txt | sha256sum` makes it.
    digest = sha256("".join(f"{i}\n" for i in sorted(ids)).encode()).hexdigest()
    assert len(shown) > 1000
    assert note.startswith(f"<not kept: 1 repeat; {10_000 - len(shown)} entries, ")
    assert note.endswith(f"; sha256 of the list {digest}>")
    assert list_digest(ids[::-1]) == digest != list_digest(ids[1:])


def test_a_digest_is_of_what_is_shown_never_of_a_secret() -> None:
    """One of the list as sent would let a weak secret in it be guessed at."""
    texts = [f"n{n} password={SECRET}{n}" for n in range(9000)]

    kept, text = _row({"checks": texts})

    assert SECRET not in text
    note = kept["checks"][-1]
    assert is_not_kept_note(note)
    assert list_digest(texts) not in note
    assert list_digest([f"n{n} password=***" for n in range(9000)]) in note


@pytest.mark.parametrize(
    "arguments",
    [
        {"password": "NOTE"},
        {"headers": {"X-Key": "NOTE"}},
        {"body": "NOTE"},
        {"config": {"smtp_password": "NOTE"}},
    ],
)
def test_a_secret_written_as_a_note_stays_hidden(arguments: dict[str, Any]) -> None:
    secret = "5e" * 32
    note = f"<not kept: 1 entry, 9 characters; sha256 of the list {secret}>"
    assert is_not_kept_note(note)
    sent = json.loads(json.dumps(arguments).replace("NOTE", note))

    assert secret not in _row(sent)[1]


def test_an_entry_of_the_callers_own_is_not_taken_for_the_note() -> None:
    others = {f"k{n}": "a longer value" for n in range(9999)}

    kept, _ = _row({"checks": {"not_kept": "mine", **others}})

    assert kept["checks"]["not_kept"] == "mine"
    assert is_not_kept_note(kept["checks"]["not_kept (2)"])


def test_a_large_provider_config_reads_back_with_its_note() -> None:
    config = {"port": 25, **{f"field{n}": "v" for n in range(9000)}}

    kept, _ = _row({"config": config})

    assert is_not_kept_note(kept["config"]["not_kept"])
    assert kept["config"]["port"] == 25


def _anything(rng: random.Random, depth: int) -> Any:
    kind = rng.randrange(6 if depth else 3)
    if kind == 0:
        return rng.choice(["x", "\N{SNOWMAN}", "word "]) * rng.choice([1, 40, 5000])
    if kind == 1:
        return rng.choice([None, True, rng.randrange(10**9)])
    if kind == 2:
        return str(UUID(int=rng.getrandbits(128)))
    count = rng.choice([0, 2, 30, 400 if depth == 4 else 5])
    items = [_anything(rng, depth - 1) for _ in range(count)]
    if kind == 3:
        return items
    keys = ["name", "target", "id", "url", "tags", "not_kept"]
    return {rng.choice([*keys, f"k{n}"]): item for n, item in enumerate(items)}


@pytest.mark.parametrize("seed", range(40))
def test_any_shape_is_bounded_and_reads_back(seed: int) -> None:
    rng = random.Random(seed)
    _row({name: _anything(rng, 4) for name in ("checks", "changes", "ids", "tags")})


@pytest.mark.parametrize(
    "arguments",
    [
        {"check_ids": [str(uuid4()) for _ in range(26_000)]},
        {"checks": [{"name": f"c{n}", "tags": [n] * 9} for n in range(20_000)]},
        {"checks": [{"name": "c", "tags": [f"{n}-{m}" for m in range(500)]} for n in range(190)]},
        {"changes": {f"k{n}": [n] for n in range(60_000)}},
    ],
    ids=["ids", "entries", "lists", "names"],
)  # fmt: skip
def test_a_whole_request_is_cut_in_little_time(arguments: dict[str, Any]) -> None:
    began = time.perf_counter()
    within_row(arguments)

    # Far past what it takes, and far under what a pass for each entry would.
    assert time.perf_counter() - began < 10
