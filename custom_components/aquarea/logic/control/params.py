"""Parameters of the control modules and of the write policy.

Every value here is a default that the owner tunes in Home Assistant. The
defaults are generic starting points, not values of a particular house.
Where a default rests on what was seen on a heat pump rather than on the
documentation, the comment says "observed".
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any


@dataclass(frozen=True)
class NumberSpec:
    """How a number parameter is shown and limited in Home Assistant."""

    key: str
    minimum: float
    maximum: float
    step: float
    unit: str | None = None


@dataclass
class ControlParams:
    """All parameters; changed at run time by the entities."""

    # --- arbiter and write policy ---
    # a change by hand holds the actuator this long (0: a change by hand is not held)
    manual_hold_minutes: float = 60.0
    # at least this long between two writes of one actuator
    min_write_interval_minutes: float = 5.0
    # a new decision must stay this long before it is written; a shift
    # increase is exempt (observed in a simulation: a delayed increase came
    # after the compressor had already stopped); the minimum time between
    # writes still applies to it
    settle_minutes: float = 5.0
    # observed: writing the shift while the compressor stands starts it; so a
    # shift decrease is only written while the compressor runs
    shift_decrease_needs_compressor: bool = True

    # --- base shift ---
    base_shift: float = 0.0

    # --- quiet mode by outdoor temperature ---
    # the damped outdoor temperature is the lower of the mean and the minimum
    # over these windows: it follows a cold spell at once and a warm spell late
    quiet_mean_hours: float = 6.0
    quiet_min_hours: float = 3.0
    # from band_low the low level applies, from band_high the high level
    quiet_band_low: float = 3.0
    quiet_band_high: float = 8.0
    quiet_hysteresis: float = 1.0
    quiet_low_level: float = 1.0
    quiet_high_level: float = 3.0
    quiet_cooling_level: float = 0.0
    # set priority and heating control with the level: level > 0 gives
    # capacity and efficiency, level 0 gives sound and comfort
    quiet_couple_priority: bool = True
    # A/B measurement: inside the low band, alternate level 0 and the low
    # level per block, blocks aligned to the UTC epoch
    quiet_time_blocks: bool = False
    quiet_block_hours: float = 4.0

    # --- overheat protection (main switch) ---
    # switch off when the minimum of the reference room over the window is above this
    overheat_off_above: float = 23.0
    overheat_window_minutes: float = 10.0
    # observed: only at minimum compressor speed does the heat pump deliver
    # more than the house takes; the minimum speed differs by model
    overheat_max_freq: float = 20.0
    overheat_min_runtime_minutes: float = 30.0
    # never switch off below this outdoor temperature; back on when it stays below
    overheat_outdoor_min: float = 0.0
    # back on when the room stays below this for the given time ...
    overheat_on_below: float = 21.0
    overheat_on_minutes: float = 15.0
    # ... and the compressor has stood at least this long
    overheat_min_pause_minutes: float = 5.0

    # --- run extension (shift + offset while a shutdown is near) ---
    run_ext_target: float = 21.0
    run_ext_offset: float = 1.0
    # shutdown is near when the flow is at least this much above its target ...
    run_ext_flow_delta: float = 2.0
    # ... for this long
    run_ext_near_minutes: float = 1.0
    # start while the room is below target minus this
    run_ext_start_hysteresis: float = 0.0
    # target reached when the room minimum over the window is above target plus this
    run_ext_end_hysteresis: float = 0.0
    run_ext_reached_minutes: float = 30.0
    # optional second room: the extension also needs it at this minimum
    run_ext_second_room_min: float = 20.0

    def update(self, key: str, value: Any) -> None:
        """Set one parameter; unknown keys are refused."""
        current = getattr(self, key)
        setattr(self, key, bool(value) if isinstance(current, bool) else float(value))

    def as_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


def switch_keys() -> list[str]:
    """Parameters that are on/off."""
    return [f.name for f in fields(ControlParams) if f.type in ("bool", bool)]


_C = "°C"
_K = "K"
_MIN = "min"
_H = "h"

NUMBER_SPECS: tuple[NumberSpec, ...] = (
    NumberSpec("manual_hold_minutes", 0, 1440, 5, _MIN),
    NumberSpec("min_write_interval_minutes", 0, 120, 1, _MIN),
    NumberSpec("settle_minutes", 0, 60, 1, _MIN),
    NumberSpec("base_shift", -5, 5, 1, _K),
    NumberSpec("quiet_mean_hours", 0.5, 24, 0.5, _H),
    NumberSpec("quiet_min_hours", 0.5, 24, 0.5, _H),
    NumberSpec("quiet_band_low", -25, 25, 0.5, _C),
    NumberSpec("quiet_band_high", -25, 25, 0.5, _C),
    NumberSpec("quiet_hysteresis", 0, 5, 0.1, _K),
    NumberSpec("quiet_low_level", 0, 3, 1),
    NumberSpec("quiet_high_level", 0, 3, 1),
    NumberSpec("quiet_cooling_level", 0, 3, 1),
    NumberSpec("quiet_block_hours", 1, 24, 1, _H),
    NumberSpec("overheat_off_above", 15, 30, 0.1, _C),
    NumberSpec("overheat_window_minutes", 1, 120, 1, _MIN),
    NumberSpec("overheat_max_freq", 0, 150, 1, "Hz"),
    NumberSpec("overheat_min_runtime_minutes", 0, 240, 1, _MIN),
    NumberSpec("overheat_outdoor_min", -25, 25, 0.5, _C),
    NumberSpec("overheat_on_below", 10, 30, 0.1, _C),
    NumberSpec("overheat_on_minutes", 0, 240, 1, _MIN),
    NumberSpec("overheat_min_pause_minutes", 0, 120, 1, _MIN),
    NumberSpec("run_ext_target", 10, 30, 0.1, _C),
    NumberSpec("run_ext_offset", 1, 5, 1, _K),
    NumberSpec("run_ext_flow_delta", 0, 10, 0.5, _K),
    NumberSpec("run_ext_near_minutes", 0, 30, 0.5, _MIN),
    NumberSpec("run_ext_start_hysteresis", 0, 3, 0.1, _K),
    NumberSpec("run_ext_end_hysteresis", 0, 3, 0.1, _K),
    NumberSpec("run_ext_reached_minutes", 1, 240, 1, _MIN),
    NumberSpec("run_ext_second_room_min", 10, 30, 0.1, _C),
)
