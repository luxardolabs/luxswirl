"""What a check needs of an agent beyond what every agent can do."""

from collections.abc import Collection, Sequence

from app.shared.agent_protocol import FEATURE_ACCEPTED_STATUSES


def can_judge(
    features: Collection[str] | None, accepted_statuses: Sequence[str] | None
) -> bool:
    """Whether an agent naming `features` judges a check by the statuses it accepts."""
    return not accepted_statuses or FEATURE_ACCEPTED_STATUSES in (features or ())
