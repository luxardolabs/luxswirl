"""The status codes an HTTP answer may carry: codes (`200`) and classes (`2xx`).

It is the one form of the check field `accepted_statuses`, which the agent judges
an answer by. Both sides read it here, so what one accepts the other can use.
"""

import re
from dataclasses import dataclass

_CODE = re.compile(r"[1-5][0-9]{2}")
_CLASS = re.compile(r"[1-5]xx")


@dataclass(frozen=True)
class AcceptedStatuses:
    """The accepted codes and classes, in the order given, each once."""

    entries: tuple[str, ...]

    @classmethod
    def parse(cls, value: object) -> AcceptedStatuses:
        """Read a list of codes and classes: `[200, "401", "3xx"]`.

        Raises:
            ValueError: No list, an empty one, or an entry that is neither a code
                from 100 to 599 nor a class from 1xx to 5xx. The message quotes
                nothing of the value.
        """
        if not isinstance(value, list) or not value:
            raise ValueError("Accepted statuses must be a list of at least one")
        entries = [str(entry).strip().lower() for entry in value]
        if not all(_CODE.fullmatch(e) or _CLASS.fullmatch(e) for e in entries):
            raise ValueError(
                "An accepted status is a code from 100 to 599 or a class like 2xx"
            )
        return cls(tuple(dict.fromkeys(entries)))

    def allows(self, status_code: int) -> bool:
        """Whether an answer with this status code is accepted."""
        return not {str(status_code), f"{status_code // 100}xx"}.isdisjoint(
            self.entries
        )

    def refusal(self, status_code: int) -> str:
        """What a check says of a status code that is not accepted."""
        if len(self.entries) == 1:
            return f"Status code {status_code} != expected {self.entries[0]}"
        return f"Status code {status_code} is not one of {', '.join(self.entries)}"
