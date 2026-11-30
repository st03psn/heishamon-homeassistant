"""Reading back saved control state: only what is plausible is taken over.

The saved state comes from a file; a wrong type, a missing key or a time
that lies in the future (the clock went back) is ignored, never an error.
"""
from __future__ import annotations

import math
from typing import Any, Optional

STATE_VERSION = 1


def number(value: Any) -> Optional[float]:
    """A finite number, else None (a bool is no number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except (OverflowError, ValueError):
        # an integer too large for a float (JSON has no limit)
        return None
    return value if math.isfinite(value) else None


def moment_not_after(value: Any, now: float) -> Optional[float]:
    """A time that has happened: not in the future."""
    at = number(value)
    return at if at is not None and at <= now else None


def flag(value: Any) -> bool:
    return value is True
