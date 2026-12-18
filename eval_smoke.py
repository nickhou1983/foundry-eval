from __future__ import annotations


def pass_rate(passed: int, total: int) -> float | None:
    """Return the pass fraction, or None for a valid empty sample."""
    for value in (passed, total):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("passed and total must be integers, not bool")
    if passed < 0 or total < 0 or passed > total:
        raise ValueError("require 0 <= passed <= total")
    if total == 0:
        return None
    return passed / total
