"""Tags added to a check and taken off it, its others kept.

Applied to the check as its row is held (CheckCoreService's update_check and
bulk_modify), so two writers that each add a tag keep both.
"""

from dataclasses import dataclass

from app.core.exceptions import ValidationException
from app.models.check_model import Check
from app.schemas.base_schema import MAX_TAGS


@dataclass(frozen=True)
class TagEdit:
    """The tags a change adds and the ones it removes."""

    add: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.add or self.remove)

    def after(self, check: Check) -> list[str]:
        """The tags `check` ends with, each once, those it keeps in their order.

        Raises:
            ValidationException: The check would carry more than MAX_TAGS
        """
        kept = [tag for tag in check.tags or [] if tag not in self.remove]
        tags = list(dict.fromkeys([*kept, *self.add]))
        if self.add and len(tags) > MAX_TAGS:
            raise ValidationException(
                f"{check.display_name} would have {len(tags)} tags; a check has at "
                f"most {MAX_TAGS}"
            )
        return tags


NO_TAG_EDIT = TagEdit()
