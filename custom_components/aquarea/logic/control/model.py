"""What the control modules work with and what they return."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any, Optional, Union


class Actuator(StrEnum):
    """A setting of the heat pump that control modules may want to change."""

    # zone 1 heating curve shift, -5 to +5 K (SetZ1HeatRequestTemperature)
    SHIFT = "shift"
    # main power switch (SetHeatpump)
    MAIN_SWITCH = "main_switch"
    # quiet mode level, quiet mode priority and heating control, written together
    QUIET = "quiet"


# commands of each actuator in the firmware, for the later write path
ACTUATOR_COMMANDS: dict[Actuator, tuple[str, ...]] = {
    Actuator.SHIFT: ("SetZ1HeatRequestTemperature",),
    Actuator.MAIN_SWITCH: ("SetHeatpump",),
    Actuator.QUIET: ("SetQuietMode", "SetQuietModePriority", "SetHeatingControl"),
}


class Priority(IntEnum):
    """Priority class of a proposal; the higher one wins."""

    BASE = 0
    EFFICIENCY = 1
    COMFORT = 2
    PROTECTION = 3
    SAFETY = 4
    # the owner changed the actuator by hand; only the arbiter uses this class
    MANUAL = 5


@dataclass(frozen=True)
class QuietSetting:
    """Quiet mode level (0 off, 1-3), priority (0 sound, 1 capacity)
    and heating control (0 comfort, 1 efficiency).

    In a proposal, None means: this part is left as it is. In the value the
    heat pump has, None means: the heat pump does not report this part (its
    topic is missing, e.g. on models without quiet mode priority). Such a
    part cannot be compared and counts as matching: the control does not
    write the group again and again because of it, and a part that turns
    unknown is no change by hand.
    """

    level: int
    priority: Optional[int] = None
    heating_control: Optional[int] = None

    def matches(self, actual: Any) -> bool:
        """True when `actual` has every part this setting asks for."""
        if not isinstance(actual, QuietSetting):
            return False
        return all(
            want is None or have is None or want == have
            for want, have in (
                (self.level, actual.level),
                (self.priority, actual.priority),
                (self.heating_control, actual.heating_control),
            )
        )

    def as_dict(self) -> dict[str, Optional[int]]:
        return {
            "level": self.level,
            "priority": self.priority,
            "heating_control": self.heating_control,
        }


Value = Union[float, bool, QuietSetting]


@dataclass(frozen=True)
class Reason:
    """Why a module proposes what it proposes.

    `key` names a translated text; `placeholders` fill it. The text itself is
    looked up by Home Assistant, the logic has no prose.
    """

    key: str
    placeholders: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "placeholders": dict(self.placeholders)}


@dataclass(frozen=True)
class Proposal:
    """What one module wants for one actuator.

    `value` None: the module has no opinion; the reason says why. Such a
    proposal is listed but never chosen.
    """

    actuator: Actuator
    module: str
    priority: Priority
    value: Optional[Value]
    reason: Reason


def same_value(wanted: Any, actual: Any) -> bool:
    """True when the actuator already has the wanted value."""
    if wanted is None or actual is None:
        return False
    if isinstance(wanted, QuietSetting):
        return wanted.matches(actual)
    if isinstance(wanted, bool) or isinstance(actual, bool):
        return bool(wanted) == bool(actual)
    return abs(float(wanted) - float(actual)) < 0.01


def value_as_data(value: Any) -> Any:
    """A value as plain data, for attributes and diagnostics."""
    if isinstance(value, QuietSetting):
        return value.as_dict()
    return value


@dataclass(frozen=True)
class ControlSnapshot:
    """Everything a module may look at, at one moment.

    A field is None while it is not known (topic not yet received, sensor
    unavailable).
    """

    now: float
    # HeishaMon is connected to the heat pump (LWT)
    online: Optional[bool] = None
    heatpump_on: Optional[bool] = None
    compressor_freq: Optional[float] = None
    defrosting: Optional[bool] = None
    # what the rooms get: "heating", "cooling", None
    room_mode: Optional[str] = None
    # the 3-way valve points to the DHW tank
    dhw_running: Optional[bool] = None
    # zone 1 follows the heating curve (the request temperature is a shift)
    heating_curve: Optional[bool] = None
    shift: Optional[float] = None
    flow_temp: Optional[float] = None
    flow_target: Optional[float] = None
    outdoor: Optional[float] = None
    room: Optional[float] = None
    second_room: Optional[float] = None
    quiet: Optional[QuietSetting] = None
    # the heat pump's own quiet mode time program is on (its clock switches the
    # quiet mode on and off, whatever level is set); None while not reported
    quiet_schedule: Optional[bool] = None
    # seconds the compressor runs now, None while it is not running
    run_seconds: Optional[float] = None
    # seconds since the compressor stopped, None while it runs or when not known
    stopped_seconds: Optional[float] = None

    @property
    def compressor_running(self) -> Optional[bool]:
        if self.compressor_freq is None:
            return None
        return self.compressor_freq > 0

    def actual(self, actuator: Actuator) -> Optional[Value]:
        """The value the actuator has now."""
        if actuator is Actuator.SHIFT:
            return self.shift
        if actuator is Actuator.MAIN_SWITCH:
            return self.heatpump_on
        return self.quiet
