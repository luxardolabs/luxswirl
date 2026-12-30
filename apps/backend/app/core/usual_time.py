"""Whether a time is unlike the usual one: the one rule, for a check that answers slower
than it did the week before and for a job's run that took much longer, or much less, than
its others.

Twice the usual, and this much more besides, so that one which takes next to nothing is
not told of for a hair's breadth.
"""

UNLIKE_FACTOR = 2.0


def much_longer(time: float, usual: float, *, by: float) -> bool:
    """Whether `time` is much longer than `usual`: twice it, and `by` more. All three
    are of one unit."""
    return time >= usual * UNLIKE_FACTOR and time >= usual + by
