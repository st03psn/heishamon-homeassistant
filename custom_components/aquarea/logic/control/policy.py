"""When a decided value may be written to the heat pump.

The rules are defaults of the parameters, not facts about every heat pump:

- nothing while HeishaMon is offline or the heat pump defrosts;
- observed: writing the shift while the compressor stands starts it, so a
  shift decrease waits until the compressor runs (shift_decrease_needs_compressor);
- observed in a simulation: an increase must go out at once, so a shift
  increase does not wait for the settle time (min_write_interval still applies);
- at least min_write_interval between two writes of one actuator, also for an increase;
- a new decision has to stay settle_minutes before it is written.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from .model import Actuator, ControlSnapshot, Reason, Value, same_value
from .params import ControlParams

MINUTE = 60.0


@dataclass(frozen=True)
class WriteVerdict:
    """Whether the decision would be written now, and why (not)."""

    write: bool
    reason: Reason


@dataclass
class WriteState:
    """What the policy remembers per actuator."""

    last_write_at: Optional[float] = None
    # the decided value and since when it is decided
    decided: Any = None
    decided_since: Optional[float] = None


def _no(key: str, placeholders: Optional[dict] = None) -> WriteVerdict:
    return WriteVerdict(False, Reason(key, placeholders or {}))


def check_write(
    actuator: Actuator,
    value: Optional[Value],
    snapshot: ControlSnapshot,
    state: WriteState,
    params: ControlParams,
) -> WriteVerdict:
    """Judge writing `value` now; also follows how long the value is decided."""
    now = snapshot.now
    # the clock went back: count from now instead of waiting until it catches up
    if state.last_write_at is not None and state.last_write_at > now:
        state.last_write_at = now
    if state.decided_since is not None and state.decided_since > now:
        state.decided_since = now
    if value is None or not same_value(value, state.decided):
        state.decided = value
        state.decided_since = now
    if value is None:
        return _no("write_no_decision")
    actual = snapshot.actual(actuator)
    if same_value(value, actual):
        return _no("write_same_value")
    if snapshot.online is not True:
        return _no("write_offline")
    if snapshot.defrosting:
        return _no("write_defrost")
    if actual is None:
        return _no("write_actual_unknown")
    increase = False
    if actuator is Actuator.SHIFT:
        if snapshot.heating_curve is not True:
            return _no("write_direct_mode")
        increase = float(value) > float(actual)
        if (
            not increase
            and params.shift_decrease_needs_compressor
            and not snapshot.compressor_running
        ):
            return _no("write_shift_decrease_idle")
    interval = params.min_write_interval_minutes * MINUTE
    if state.last_write_at is not None and now - state.last_write_at < interval:
        return _no("write_min_interval", {"minutes": params.min_write_interval_minutes})
    settle = params.settle_minutes * MINUTE
    if not increase and state.decided_since is not None and now - state.decided_since < settle:
        return _no("write_settling", {"minutes": params.settle_minutes})
    return WriteVerdict(True, Reason("write_now"))


def note_written(state: WriteState, now: float) -> None:
    """A write went out (used by the later live write path)."""
    state.last_write_at = now
