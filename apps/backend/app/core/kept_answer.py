"""What the server keeps of an answer an agent sends with a result."""

# The most of a failed answer kept.
KEPT_ANSWER_CHARS = 4096


def kept_answer(success: bool, answer: str | None, *, keeps: bool | None) -> str | None:
    """The start of a failed `answer`, for a check that `keeps` it; None for any other.
    An answer can hold personal data or a token."""
    if success or not answer or not keeps:
        return None
    return answer[:KEPT_ANSWER_CHARS]
