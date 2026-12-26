"""What a page shows of a check's place among the checks it depends on."""

from dataclasses import dataclass

from app.core.dependency_chain import told_moves
from app.models.check_model import Check


@dataclass(frozen=True)
class DependencyInfo:
    """Where a check stands in its chain, for a page: what it depends on, nearest
    first, each with whether it is up now (None while it is disabled or silent), how
    many checks depend on it, and how many with those that depend on them."""

    ancestors: list[tuple[Check, bool | None]]
    dependent_count: int
    descendant_count: int

    @property
    def on_delete(self) -> str | None:
        """What a delete of the check does to its dependents (`told_moves`)."""
        if not self.dependent_count:
            return None
        parent = self.ancestors[0][0].display_name if self.ancestors else None
        return told_moves([(parent, self.dependent_count)])
