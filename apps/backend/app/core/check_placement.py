"""Where a check says it runs: on its own agent, or on those a selector matches."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal
from uuid import UUID

from app.core.exceptions import ValidationException
from app.models.enum_model import AssignmentMode

# What a selector names agents by: `agent_ids` holds agent NAMES, and wins over `tags`.
_NAMES = "agent_ids"
_TAGS = "tags"
_MATCH_MODES = ("all", "any")


class Placement(dict[UUID, list[UUID]]):
    """The agents that run each check placed by a selector, by the check's id
    (`AgentAssignmentCoreService.placement`); a manual check, run by its own
    agent, is not in it.

    `stand_ins` holds the rest of a distribute check's pool. Its results say how
    the check is while the agent that runs it has none recent, as after a move
    from one agent of the pool to another, and never otherwise.
    """

    def __init__(self) -> None:
        super().__init__()
        self.stand_ins: dict[UUID, list[UUID]] = {}


def _texts(value: object) -> list[str] | None:
    """`value` when it is a list of strings, else None."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return value


def _read(selector: Mapping[str, object]) -> tuple[str, list[str] | None] | None:
    """The key a selector names agents by and its list (None: no list of strings), or
    None when it names none by either."""
    for key in (_NAMES, _TAGS):
        if selector.get(key) is not None:
            return key, _texts(selector[key])
    return None


def stored_selector(value: object) -> object:
    """A stored selector as it is shown: none when it is no object at all."""
    return value if isinstance(value, dict) else None


def unreadable(selector: object) -> bool:
    """Whether a stored selector is no object at all, or names agents by something
    that is no list of strings. It matches no agent."""
    if not isinstance(selector, Mapping):
        return selector is not None
    named = _read(selector)
    return named is not None and named[1] is None


def selects(selector: object, name: str | None, tags: Sequence[str] | None) -> bool:
    """Whether a selector matches the agent of `name` and `tags`.

    `{"agent_ids": [...]}` matches the agents of those names, `{"tags": [...]}` those
    with every tag, or with one of them under `"match_mode": "any"`. A stored one is
    read whatever its shape: one no rule reads matches nothing.
    """
    if not isinstance(selector, Mapping):
        return False
    named = _read(selector)
    if named is None:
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


def names_agents_by(selector: object) -> Literal["names", "tags"] | None:
    """What a stored selector names agents by, or None when no rule reads it, so
    that it matches no agent."""
    named = _read(selector) if isinstance(selector, Mapping) else None
    if named is None or named[1] is None:
        return None
    return "names" if named[0] == _NAMES else "tags"


def copied_selector(selector: object) -> dict[str, Any] | None:
    """A stored `selector` as a copy of its check takes it: none when it is no object
    at all. A stored mode other than
    exactly `any` asks for every tag, while a write takes `ANY` as `any`: the copy says
    `all`, so it runs on the agents its source runs on."""
    if not isinstance(selector, Mapping):
        return None
    copied = dict(selector)
    if copied.get("match_mode") not in (None, "any"):
        copied["match_mode"] = "all"
    return copied


def writable_selector(selector: dict[str, Any]) -> dict[str, Any]:
    """`selector` as a write stores it: its null `agent_ids`, `tags` and `match_mode`
    left out, a `match_mode` of any case in lower case, any other key kept.

    Raises:
        ValueError: One of them is nothing the matcher reads.
    """
    for key in (_NAMES, _TAGS):
        if selector.get(key) is not None and _texts(selector[key]) is None:
            raise ValueError(f"{key} must be a list of strings")
    mode = selector.get("match_mode")
    if isinstance(mode, str):
        mode = mode.lower()
        selector = {**selector, "match_mode": mode}
    if mode not in (None, *_MATCH_MODES):
        raise ValueError("match_mode must be all or any")
    return {
        key: value
        for key, value in selector.items()
        if value is not None or key not in (_NAMES, _TAGS, "match_mode")
    }


def _names_no_agents(selector: object) -> bool:
    """Whether a selector matches no agent, whatever agents there are: no rule reads
    it, it lists no name, or it asks for any one of no tags."""
    if not isinstance(selector, Mapping) or names_agents_by(selector) is None:
        return True
    if names_agents_by(selector) == "names":
        return not selector[_NAMES]
    return selector.get("match_mode") == "any" and not selector[_TAGS]


def require_selector(mode: str | None, selector: Mapping[str, Any] | None) -> None:
    """Refuse a replicate or distribute check that names no agents: nothing would
    run it.

    Raises:
        ValidationException: It names none.
    """
    if mode not in (None, AssignmentMode.MANUAL) and _names_no_agents(selector):
        raise ValidationException(
            f"A {mode} check needs an agent_selector: the agents it runs on"
        )
