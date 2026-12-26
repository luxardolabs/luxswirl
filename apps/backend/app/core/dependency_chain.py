"""Chains of dependencies between checks: the links, and what makes one valid.

A check depends on at most one parent, which may depend on one of its own: a
switch, a hypervisor, a VM, a service. A chain never loops and holds at most
`MAX_DEPENDENCY_CHAIN` checks, so every walk along one is a fixed size.
"""

from collections.abc import Iterable, Mapping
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
