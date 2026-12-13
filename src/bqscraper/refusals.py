"""Detect explicit HTTP refusals and common human-verification pages."""

REFUSAL_STATUSES = frozenset({403, 429, 503})
CHALLENGE_MARKERS = (
    b"verify you are human",
    b"are you a robot",
    b"not a robot",
    b"access denied",
    b"request blocked",
    b"just a moment...",
)


def is_refusal(status: int, body: bytes) -> bool:
    if status in REFUSAL_STATUSES:
        return True
    if status != 200:
        return False
    lowered = body.lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)
