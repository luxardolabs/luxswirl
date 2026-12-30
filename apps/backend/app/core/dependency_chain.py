"""Chains of dependencies between checks: the links, and what makes one valid.

A check depends on at most one parent, which may depend on one of its own: a
switch, a hypervisor, a VM, a service. A chain never loops and holds at most
`MAX_DEPENDENCY_CHAIN` checks, so every walk along one is a fixed size.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from uuid import UUID

# The most checks one chain holds, from the check that depends on nothing down.
MAX_DEPENDENCY_CHAIN = 8


class DependencyLinks:
    """Which check depends on which, for every check that depends on one."""

    def __init__(self, parents: Mapping[UUID, UUID]) -> None:
        self._parents = dict(parents)
        self._children: dict[UUID, set[UUID]] = {}
        for child, parent in self._parents.items():
            self._children.setdefault(parent, set()).add(child)

    def parent(self, check_id: UUID) -> UUID | None:
        """What `check_id` depends on."""
        return self._parents.get(check_id)

    def ancestors(self, check_id: UUID) -> list[UUID]:
        """What `check_id` depends on, nearest first; a loop is walked once, and
        never names the check itself."""
        found: list[UUID] = []
        above = self._parents.get(check_id)
        while above is not None and above != check_id and above not in found:
            found.append(above)
            above = self._parents.get(above)
        return found

    def height(self, check_id: UUID) -> int:
        """How many checks the longest chain from `check_id` down holds, itself
        included; one past the limit is not measured further."""
        level, height, seen = {check_id}, 0, {check_id}
        while level and height <= MAX_DEPENDENCY_CHAIN:
            height += 1
            level = {
                child for each in level for child in self._children.get(each, ())
            } - seen
            seen |= level
        return height

    def linked(self, check_ids: Iterable[UUID]) -> set[UUID]:
        """Those of `check_ids` that depend on a check, or that one depends on."""
        return {
            each
            for each in check_ids
            if self._children.get(each) or each in self._parents
        }

    def descendants(self, check_ids: Iterable[UUID]) -> set[UUID]:
        """Every check that depends on one of `check_ids`, at any distance."""
        found: set[UUID] = set()
        level = set(check_ids)
        while level:
            level = {
                child for each in level for child in self._children.get(each, ())
            } - found
            found |= level
        return found

    def moved_up(self, deleted: Collection[UUID]) -> dict[UUID, UUID | None]:
        """Where a delete of `deleted` leaves each check that depends on one of
        them and stays: under the nearest check above it that stays, or None. A
        chain only loses checks by it, so it stays a valid one."""
        gone = set(deleted)
        moved: dict[UUID, UUID | None] = {}
        for each in gone & self._children.keys():
            stay = self._staying(each, gone)
            for child in self._children[each] - gone:
                # Never the child itself, which a loop stored by hand has above it.
                moved[child] = next((check for check in stay if check != child), None)
        return moved

    def _staying(self, check_id: UUID, gone: Collection[UUID]) -> list[UUID]:
        """What `check_id` depends on but what is in `gone`, nearest first."""
        return [check for check in self.ancestors(check_id) if check not in gone]

    def agents_moved_up(
        self, parents: Mapping[UUID, UUID], deleted: Collection[UUID]
    ) -> dict[UUID, UUID | None]:
        """Where a delete of `deleted` leaves each agent that depends on one of them
        (`parents`, by agent): as `moved_up` leaves a check."""
        return {
            agent_id: next(iter(self._staying(check_id, deleted)), None)
            for agent_id, check_id in parents.items()
            if check_id in deleted
        }

    def cut(self, check_id: UUID) -> None:
        """Have `check_id` depend on nothing."""
        parent = self._parents.pop(check_id, None)
        if parent is not None:
            self._children[parent].discard(check_id)

    def link(self, check_id: UUID, parent_id: UUID) -> None:
        """Have `check_id` depend on `parent_id` in place of what it did."""
        self.cut(check_id)
        self._parents[check_id] = parent_id
        self._children.setdefault(parent_id, set()).add(check_id)

    def refusal(self, check_id: UUID, parent_id: UUID) -> str | None:
        """Why `check_id` may not depend on `parent_id`; None when it may."""
        return chain_refusal(
            check_id, [parent_id, *self.ancestors(parent_id)], self.height(check_id)
        )


# The most checks a delete's confirmation names as where dependents move to.
_MOVES_NAMED = 3


def told_moves(
    moves: Sequence[tuple[str | None, int]], who: str = "Dependents"
) -> str | None:
    """What a delete does to the checks (or the agents, as `who` calls them) that depend
    on what it removes, for its confirmation: how many go to each check, by name (None
    for those left with no parent). None when it moves none."""
    to = sorted(
        ((name, count) for name, count in moves if name is not None),
        key=lambda move: (-move[1], move[0]),
    )
    said = []
    if to:
        named = [f"{count} to '{name}'" for name, count in to[:_MOVES_NAMED]]
        if rest := to[_MOVES_NAMED:]:
            others = "another" if len(rest) == 1 else f"{len(rest)} others"
            named.append(f"{sum(count for _, count in rest)} to {others}")
        said.append(f"{who} that move up: {', '.join(named)}.")
    alone = sum(count for name, count in moves if name is None)
    if alone:
        said.append(f"{who} left with no parent: {alone}.")
    return " ".join(said) or None


def chain_refusal(check_id: UUID | None, above: list[UUID], height: int) -> str | None:
    """Why a check may not depend on the first of `above`, that parent and what it
    depends on, nearest first; `height` is how many checks hang in the check's own
    longest chain, itself included. None when it may."""
    if above and check_id == above[0]:
        return "A check cannot depend on itself"
    if check_id is not None and check_id in above:
        return "The check it would depend on depends on this one already"
    if len(above) + height > MAX_DEPENDENCY_CHAIN:
        return (
            f"A chain of dependencies holds at most {MAX_DEPENDENCY_CHAIN} checks; "
            f"this would make one of {len(above) + height}"
        )
    return None
