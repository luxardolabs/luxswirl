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
    text = json.dumps(kept, ensure_ascii=False)
    assert len(text.encode()) <= ROW_LENGTH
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
    sent = [_written(decoy, n % ways) for n in range(4000)] + [str(hidden)]
    # Both are acted on, once each.
    assert AdminBulkChecks(check_ids=sent).ids == [decoy, hidden]

    kept, _ = _row({"check_ids": sent})

    assert kept["check_ids"] == [sent[0], str(hidden), "<not kept: 3999 repeats>"]


def test_a_large_first_entry_does_not_hide_the_next() -> None:
    padding: dict[str, Any] = {"name": "decoy", "n": ["y"] * 30_000}
    padding["query"] = [f"{n} " * 500 for n in range(200)]
    checks = [padding, {"name": "hidden-check", "target": "https://203.0.113.9"}]

    kept, _ = _row({"checks": checks})

    assert kept["checks"][0]["name"] == "decoy"
    assert is_not_kept_note(kept["checks"][0]["query"][-1])
    assert kept["checks"][1] == checks[1]


def test_every_entry_that_does_not_fit_keeps_what_names_it() -> None:
    checks = [
        {
            "description": "word " * 700,
            **{f"note{m}": "word " * 700 for m in range(30)},
            "name": f"check-{n}",
            "target": f"https://user:{SECRET}@203.0.113.{n}/{SECRET}",
        }
        for n in range(200)
    ]

    kept, text = _row({"checks": checks, "agent_id": "a" * 36})

    assert kept["agent_id"] == "a" * 36
    *entries, _ = kept["checks"]
    assert len(entries) == 200
    for n, entry in enumerate(entries):
        assert (entry["name"], entry["target"]) == (
            f"check-{n}",
            f"https://203.0.113.{n}",
        )
    assert "<not kept: parts of 200 entries; sha256 " in text
    assert SECRET not in text


@pytest.mark.parametrize("padding", ["shorter", "longer"])
def test_a_long_list_beside_the_ids_does_not_take_their_room(padding: str) -> None:
    ids = [str(uuid4()) for _ in range(3600)]
    tags = [f"tag-{n}" for n in range(9000 if padding == "shorter" else 30_000)]

    kept, _ = _row({"check_ids": ids, "changes": {"add_tags": tags}})

    assert len(kept["check_ids"]) > 500
    assert len(kept["changes"]["add_tags"]) > 500


def test_an_entrys_selector_is_kept_in_part() -> None:
    names = [f"agent-{n}" for n in range(14_000)]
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
    # As `LC_ALL=C sort -u ids.txt | sha256sum` begins it.
    digest = sha256("".join(f"{i}\n" for i in sorted(ids)).encode()).hexdigest()[:32]
    assert len(shown) > 1000
    assert note.startswith(f"<not kept: 1 repeat; {10_000 - len(shown)} entries, ")
    assert note.endswith(f"; sha256 {digest}>")
    assert list_digest(ids[::-1]) == digest != list_digest(ids[1:])


def test_a_digest_is_of_what_is_shown_never_of_a_secret() -> None:
    """One of the list as sent would let a weak secret in it be guessed at."""
    texts = [f"n{n} password={SECRET}{n}" for n in range(14_000)]

    kept, text = _row({"checks": texts})

    assert SECRET not in text
    note = kept["checks"][-1]
    assert is_not_kept_note(note)
    assert list_digest(texts) not in note
    assert list_digest([f"n{n} password=***" for n in range(14_000)]) in note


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
    secret = "5e" * 16
    note = f"<not kept: 1 entry, 9 characters; sha256 {secret}>"
    assert is_not_kept_note(note)
    sent = json.loads(json.dumps(arguments).replace("NOTE", note))

    assert secret not in _row(sent)[1]


def test_an_entry_of_the_callers_own_is_not_taken_for_the_note() -> None:
    others = {f"k{n}": "a longer value" for n in range(14_000)}

    kept, _ = _row({"checks": {"not_kept": "mine", **others}})

    assert kept["checks"]["not_kept"] == "mine"
    assert is_not_kept_note(kept["checks"]["not_kept (2)"])


def test_a_large_provider_config_reads_back_with_its_note() -> None:
    config = {"port": 25, **{f"field{n}": "v" for n in range(14_000)}}

    kept, _ = _row({"config": config})

    assert is_not_kept_note(kept["config"]["not_kept"])
    assert kept["config"]["port"] == 25


GRIN = "\N{GRINNING FACE}"


@pytest.mark.parametrize("char", ["x", '"', "\x01", "\N{SNOWMAN}", GRIN])
def test_long_names_do_not_hide_an_entry(char: str) -> None:
    """However many bytes a name's characters take, each entry keeps the start of it."""
    checks = [
        {
            "name": f"{n:03}" + char * 250,
            "target": f"https://host-{n}.example.com",
            "description": char * 900,
        }
        for n in range(400)
    ]
    checks[-1]["name"] = "HIDDEN" + char * 249

    kept, _ = _row({"checks": checks})

    *entries, note = kept["checks"]
    assert [entry["name"][:3] for entry in entries] == [
        *(f"{n:03}" for n in range(399)),
        "HID",
    ]
    assert entries[-1]["name"].endswith("... <255 characters>")
    assert list_digest(checks) in note


@pytest.mark.parametrize("groups", [220, 500])
def test_each_list_inside_an_entry_is_counted_and_proven(groups: int) -> None:
    """The largest page a call can write: a check put in one group of it is proven to
    have been there, under the group's own name."""
    ids = [str(uuid4()) for _ in range(40)]
    items = [
        {"type": "group", "name": f"{n:03}" + GRIN * 97, "checks": ids[:30]}
        for n in range(groups)
    ]
    items[-1]["checks"] = [*ids[:29], ids[-1]]

    kept, _ = _row({"status_page_id": str(uuid4()), "items": items})

    *entries, note = kept["items"]
    assert len(entries) == groups
    assert list_digest(items) in note
    for sent, entry in zip(items, entries, strict=True):
        assert entry["name"][:3] == sent["name"][:3]
        assert (
            f"30 entries, 1200 characters; sha256 {list_digest(sent['checks'])}>"
            in (entry["checks"][-1])
        )


def test_repeats_go_at_every_depth_before_anything_else() -> None:
    one, other = str(uuid4()), str(uuid4())
    items = [
        {"type": "group", "name": f"g{n}", "checks": [one] * 100 + [other]}
        for n in range(200)
    ]

    kept, _ = _row({"items": items})

    assert kept["items"] == [
        item | {"checks": [one, other, "<not kept: 99 repeats>"]} for item in items
    ]


def test_an_entry_dressed_in_every_naming_field_hides_no_other() -> None:
    names = ("name", "hostname", "slug", "id", "target", "url", "connection_string")
    checks = [{name: f"{n}-{name}" + "x" * 300 for name in names} for n in range(700)]

    kept, _ = _row({"checks": checks})

    *entries, note = kept["checks"]
    assert len(entries) == 700
    assert all(e["name"].startswith(f"{n}-name") for n, e in enumerate(entries))
    assert note.startswith("<not kept: parts of 700 entries; sha256 ")


def test_no_argument_of_the_call_is_dropped_for_another() -> None:
    deep: Any = [f"{n}" for n in range(40)]
    for _ in range(3):
        deep = {f"k{n}": deep for n in range(12)}
    checks = [str(uuid4()) for _ in range(9000)]

    kept, _ = _row({"changes": deep, "check_ids": checks})

    assert list_digest(checks) in kept["check_ids"][-1]


HOST = "a" * 60 + "." + "b" * 60 + ".registrable.example"
_LISTS = {f"x{m}": [f"{m}-{n}-" + "v" * 60 for n in range(1500)] for m in range(4)}


def _tree(branches: int, levels: int) -> Any:
    """Objects within objects, none of whose entries is a list's."""
    if levels == 0:
        return "v" * 60
    return {f"k{n}": _tree(branches, levels - 1) for n in range(branches)}


@pytest.mark.parametrize("padding", [_tree(8, 4), _LISTS], ids=["tree", "lists"])
@pytest.mark.parametrize("place", ["before", "after"])
def test_what_an_update_sets_is_shown_whole_beside_any_padding(
    padding: Any, place: str
) -> None:
    named = {
        # Each of these is written out in six bytes: no name is longer.
        "display_name": "\x01" * 255,
        "target": f"https://{HOST}/moved",
        "interval_seconds": 61,
        "timeout_seconds": 11,
        "retry_attempts": 1,
        "retry_interval_seconds": 5,
        "resend_notification_after": 3,
        "verify_ssl": False,
    }
    selector = {"agent_selector": padding}
    changes = {**selector, **named} if place == "before" else {**named, **selector}

    kept, _ = _row({"check_id": "c" * 36, "changes": changes})

    assert kept["check_id"] == "c" * 36
    shown = {name: kept["changes"][name] for name in named}
    assert shown == named | {"target": f"https://{HOST}"}
    assert "not kept: " in json.dumps(kept["changes"]["agent_selector"])


def test_many_other_fields_do_not_hide_the_ones_that_name() -> None:
    others = {f"k{n}": _tree(4, 2) for n in range(200)}

    kept, _ = _row({"changes": {**others, "target": "https://203.0.113.9"}})

    assert kept["changes"]["target"] == "https://203.0.113.9"


def test_a_call_of_long_names_alone_still_leaves_a_row() -> None:
    """More than any tool takes, so such a call is refused; its row says what it can."""
    names = ("name", "slug", "id", "target", "url", "hostname", "agent_name")
    long = {name: f"{name}-" + "\N{SNOWMAN}" * 600 for name in names}
    arguments = {f"k{n}": {**long, **_tree(50, 1)} for n in range(20)}

    kept, _ = _row({"check_id": "c" * 36, **arguments})

    assert kept["check_id"] == "c" * 36
    assert len(kept) == 21


def test_a_number_json_has_not_loses_no_row() -> None:
    kept, _ = _row({"checks": [{"timeout_seconds": float("nan")}], "n": float("inf")})

    assert kept == {"checks": [{"timeout_seconds": "nan"}], "n": "inf"}


def test_a_number_written_out_at_length_is_counted_as_stored() -> None:
    kept, _ = _row({"checks": [n * 1e300 for n in range(1, 9000)]})

    assert is_not_kept_note(kept["checks"][-1])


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
    began = time.process_time()
    within_row(arguments)

    # Far past what it takes, and far under what a pass for each entry would.
    assert time.process_time() - began < 10
