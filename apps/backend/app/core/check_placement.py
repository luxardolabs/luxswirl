"""Where a check says it runs: on its own agent, or on those a selector matches."""

from collections.abc import Mapping, Sequence
from typing import Any

from app.core.exceptions import ValidationException
from app.models.enum_model import AssignmentMode

# What a selector names agents by: `agent_ids` holds agent NAMES, and wins over `tags`.
_NAMES = "agent_ids"
_TAGS = "tags"
_MATCH_MODES = ("all", "any")


def _texts(value: object) -> list[str] | None:
    """`value` when it is a list of strings, else None."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return value


def _read(selector: Mapping[str, Any]) -> tuple[str, list[str] | None] | None:
    """The key a selector names agents by and its list (None: no list of strings), or
    None when it names none by either."""
    for key in (_NAMES, _TAGS):
        if selector.get(key) is not None:
            return key, _texts(selector[key])
    return None


def unreadable(selector: Mapping[str, Any] | None) -> bool:
    """Whether a stored selector names agents by something that is no list of
    strings. It matches no agent."""
    named = _read(selector) if selector else None
    return named is not None and named[1] is None


def selects(
    selector: Mapping[str, Any] | None, name: str | None, tags: Sequence[str] | None
) -> bool:
    """Whether a selector matches the agent of `name` and `tags`.

    `{"agent_ids": [...]}` matches the agents of those names, `{"tags": [...]}` those
    with every tag, or with one of them under `"match_mode": "any"`. A stored one is
    read whatever its shape: one no rule reads matches nothing.
    """
    named = _read(selector) if selector else None
    if not selector or named is None:
        return False
    key, wanted = named
    if wanted is None:
        return False
    if key == _NAMES:
        return name in wanted
    if not tags:
        return False
    held = {tag.strip() for tag in tags if tag and tag.strip()}
    if selector.get("match_mode") == "any":
        return not held.isdisjoint(wanted)
    return held.issuperset(wanted)


def writable_selector(selector: dict[str, Any]) -> dict[str, Any]:
    """`selector` as a write stores it: its null `agent_ids`, `tags` and `match_mode`
    left out, any other key kept.

    Raises:
        ValueError: One of them is nothing the matcher reads.
    """
    for key in (_NAMES, _TAGS):
        if selector.get(key) is not None and _texts(selector[key]) is None:
            raise ValueError(f"{key} must be a list of strings")
    if selector.get("match_mode") not in (None, *_MATCH_MODES):
        raise ValueError("match_mode must be all or any")
    return {
        key: value
        for key, value in selector.items()
        if value is not None or key not in (_NAMES, _TAGS, "match_mode")
    }


def require_selector(mode: str | None, selector: Mapping[str, Any] | None) -> None:
    """Refuse a replicate or distribute check that names no agents: nothing would
    run it, and an import refuses it.

    Raises:
        ValidationException: It names none.
    """
    if mode not in (None, AssignmentMode.MANUAL) and not selector:
        raise ValidationException(
            f"A {mode} check needs an agent_selector: the agents it runs on"
        )
