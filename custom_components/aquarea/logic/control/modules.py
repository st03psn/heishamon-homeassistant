"""The control modules.

A module gets the inputs of one moment and returns one proposal per
actuator it works on. It never writes anything and never assumes that its
last proposal was carried out: what it remembers between calls is its own
reasoning (hysteresis, timers) and what it saw the heat pump do.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol

from .model import Actuator, ControlSnapshot, Priority, Proposal, QuietSetting, Reason
from .params import ControlParams
from .persist import flag, moment_not_after, number
from .window import SampleWindow

MINUTE = 60.0
HOUR = 3600.0
# a window counts as filled when this share of it has valid values
MIN_COVERAGE = 0.9
# the flag "second room warm enough" falls again this far below its minimum
SECOND_ROOM_RESET_MARGIN = 0.2
# the run extension ends when the rooms are not heated for this long
RUN_EXT_NOT_HEATING_MINUTES = 30.0
# overheat protection: back on when the outdoor temperature stays below the minimum this long
OVERHEAT_OUTDOOR_MINUTES = 10.0
# overheat protection: an off seen within this time after wanting off counts as its own pause
OVERHEAT_LATCH_MINUTES = 10.0


@dataclass
class Inputs:
    """What a module may look at."""

    snapshot: ControlSnapshot
    params: ControlParams
    room: SampleWindow
    second_room: SampleWindow
    outdoor: SampleWindow
    # a second room sensor is configured
    has_second_room: bool = False

    @property
    def now(self) -> float:
        return self.snapshot.now


class ControlModule(Protocol):
    """Interface of a control module."""

    key: str
    actuators: tuple[Actuator, ...]

    def evaluate(self, inputs: Inputs) -> list[Proposal]:
        """Return one proposal per actuator in `actuators` (value None: no opinion)."""
        ...

    def export_state(self) -> dict:
        """What the module keeps over a restart, as plain data (may be empty)."""
        ...

    def restore_state(self, data: dict, now: float) -> None:
        """Take `export_state` back; ignore what is wrong."""
        ...


def _round(value: Optional[float], digits: int = 1) -> Optional[float]:
    return None if value is None else round(value, digits)


class ShiftBaseModule:
    """The shift the heat pump has when no other module wants something."""

    key = "shift_base"
    actuators = (Actuator.SHIFT,)

    def export_state(self) -> dict:
        return {}

    def restore_state(self, data: dict, now: float) -> None:
        """Nothing to keep."""

    def evaluate(self, inputs: Inputs) -> list[Proposal]:
        snapshot = inputs.snapshot
        if snapshot.heating_curve is False:
            return [self._none("reason_direct_mode")]
        value = float(round(inputs.params.base_shift))
        return [
            Proposal(
                Actuator.SHIFT,
                self.key,
                Priority.BASE,
                value,
                Reason("reason_base_shift", {"shift": value}),
            )
        ]

    def _none(self, key: str) -> Proposal:
        return Proposal(Actuator.SHIFT, self.key, Priority.BASE, None, Reason(key))


def damped_outdoor(inputs: Inputs) -> Optional[float]:
    """The lower of the outdoor mean and minimum over their windows.

    Right after a start the windows are only partly filled; what is there
    is used. None while the outdoor temperature is not known now.
    """
    if inputs.snapshot.outdoor is None:
        return None
    params = inputs.params
    mean = inputs.outdoor.mean(inputs.now, params.quiet_mean_hours * HOUR)
    low = inputs.outdoor.minimum(inputs.now, params.quiet_min_hours * HOUR)
    candidates = [v for v in (mean, low) if v is not None]
    return min(candidates) if candidates else inputs.snapshot.outdoor


class QuietModeModule:
    """Quiet mode level by the damped outdoor temperature, with hysteresis.

    Below band_low: off. From band_low: the low level. From band_high: the
    high level. A level is kept until the temperature falls `hysteresis`
    below its threshold. Optional A/B time blocks inside the low band.
    """

    key = "quiet_mode"
    actuators = (Actuator.QUIET,)

    def __init__(self) -> None:
        # the band (0 off, 1 low, 2 high) of the last call; only this module's own reasoning
        self.band: int = 0

    def export_state(self) -> dict:
        return {"band": self.band}

    def restore_state(self, data: dict, now: float) -> None:
        """Keep the band, so a restart does not flip the level inside the hysteresis."""
        band = number(data.get("band"))
        if band in (0.0, 1.0, 2.0):
            self.band = int(band)

    def evaluate(self, inputs: Inputs) -> list[Proposal]:
        snapshot = inputs.snapshot
        params = inputs.params
        if snapshot.quiet_schedule is True:
            # the heat pump's own time program switches the quiet mode on its clock:
            # writing a level would fight it, so no opinion (an unknown state counts as off)
            return [self._none("reason_quiet_schedule_on")]
        if snapshot.room_mode is None:
            return [self._none("reason_mode_unknown")]
        if snapshot.room_mode == "cooling":
            level = int(round(params.quiet_cooling_level))
            return [self._propose(level, params, Reason("reason_quiet_cooling", {"level": level}))]
        if snapshot.room_mode != "heating":
            return [self._none("reason_mode_unknown")]
        outdoor = damped_outdoor(inputs)
        if outdoor is None:
            return [self._none("reason_outdoor_unavailable")]

        low, high, h = params.quiet_band_low, params.quiet_band_high, params.quiet_hysteresis
        if outdoor >= high or (self.band == 2 and outdoor >= high - h):
            band = 2
        elif outdoor >= low or (self.band >= 1 and outdoor >= low - h):
            band = 1
        else:
            band = 0
        self.band = band
        placeholders = {"outdoor": _round(outdoor), "low": low, "high": high}

        if band == 2:
            level = int(round(params.quiet_high_level))
            return [self._propose(level, params, Reason("reason_quiet_high", {**placeholders, "level": level}))]
        if band == 0:
            return [self._propose(0, params, Reason("reason_quiet_off", placeholders))]
        low_level = int(round(params.quiet_low_level))
        if params.quiet_time_blocks:
            block_seconds = max(1.0, params.quiet_block_hours) * HOUR
            block = int(inputs.now // block_seconds)
            level = low_level if block % 2 == 1 else 0
            return [
                self._propose(
                    level,
                    params,
                    Reason("reason_quiet_block", {**placeholders, "block": block, "level": level}),
                )
            ]
        return [self._propose(low_level, params, Reason("reason_quiet_low", {**placeholders, "level": low_level}))]

    def _propose(self, level: int, params: ControlParams, reason: Reason) -> Proposal:
        level = max(0, min(3, level))
        if params.quiet_couple_priority:
            coupled = 1 if level > 0 else 0
            value = QuietSetting(level, coupled, coupled)
        else:
            value = QuietSetting(level)
        return Proposal(Actuator.QUIET, self.key, Priority.EFFICIENCY, value, reason)

    def _none(self, key: str) -> Proposal:
        return Proposal(Actuator.QUIET, self.key, Priority.EFFICIENCY, None, Reason(key))


# the reasons a pause is released for (what `releasing` may hold)
RELEASE_REASONS = (
    "reason_overheat_on_no_room",
    "reason_overheat_on",
    "reason_overheat_on_outdoor_cold",
)


class OverheatProtectionModule:
    """Switch the heat pump off while the reference room is too warm.

    Off is wanted while all hold: rooms are heated (not DHW), the compressor
    has run at least the minimum run time and runs at most at the given
    frequency, no defrost, HeishaMon online, the outdoor temperature is not
    below its minimum, and the lowest room temperature over the window is
    above the threshold.

    Only once the main switch is seen off shortly after that, the module
    holds a pause: it keeps proposing off until the room is cold again (or
    its sensor is gone, or it is cold outside) and the compressor has stood
    the minimum pause, then it proposes on until the switch is seen on.
    Someone switching on during the pause ends it.
    """

    key = "overheat_protection"
    actuators = (Actuator.MAIN_SWITCH,)

    def __init__(self) -> None:
        self.paused = False
        # reason key of the release while it waits for the switch to be seen on
        self.releasing: Optional[str] = None
        self.wanted_off_at: Optional[float] = None

    def export_state(self) -> dict:
        return {
            "paused": self.paused,
            "releasing": self.releasing,
            "wanted_off_at": self.wanted_off_at,
        }

    def restore_state(self, data: dict, now: float) -> None:
        """Take the pause back, however old it is.

        A pause lost while the switch is off would leave the heat pump off with
        nobody to switch it on. The release is state-based (room cold, sensor
        gone, cold outside, switched on by someone), so an old pause ends by
        itself. The room window has to fill again first.
        """
        if flag(data.get("paused")):
            self.paused = True
            releasing = data.get("releasing")
            self.releasing = releasing if releasing in RELEASE_REASONS else None
        # a moment in the future means the clock went back
        self.wanted_off_at = moment_not_after(data.get("wanted_off_at"), now)

    def evaluate(self, inputs: Inputs) -> list[Proposal]:
        snapshot = inputs.snapshot
        if self.paused:
            return [self._while_paused(inputs)]
        proposal, wants_off = self._off_wanted(inputs)
        if wants_off:
            self.wanted_off_at = inputs.now
        elif (
            snapshot.heatpump_on is False
            and self.wanted_off_at is not None
            and inputs.now - self.wanted_off_at <= OVERHEAT_LATCH_MINUTES * MINUTE
        ):
            # the switch went off right after wanting off: this is our pause
            self.paused = True
            self.wanted_off_at = None
            return [self._while_paused(inputs)]
        return [proposal]

    def _off_wanted(self, inputs: Inputs) -> tuple[Proposal, bool]:
        snapshot = inputs.snapshot
        params = inputs.params
        if snapshot.heatpump_on is False and self.wanted_off_at is not None:
            # already off (by us, if it was quick): judged by the latch above
            return self._none("reason_overheat_switch_off"), False
        missing = [
            name
            for name, value in (
                ("online", snapshot.online),
                ("main_switch", snapshot.heatpump_on),
                ("compressor", snapshot.compressor_freq),
                ("room_mode", snapshot.room_mode),
                ("outdoor", snapshot.outdoor),
                ("room", snapshot.room),
            )
            if value is None
        ]
        if missing:
            return self._none("reason_input_unavailable", {"inputs": ", ".join(missing)}), False
        if not snapshot.online:
            return self._none("reason_offline"), False
        if not snapshot.heatpump_on:
            return self._none("reason_overheat_switch_off"), False
        if snapshot.room_mode != "heating" or snapshot.dhw_running:
            return self._none("reason_not_heating"), False
        if snapshot.defrosting:
            return self._none("reason_defrost"), False
        window = params.overheat_window_minutes * MINUTE
        room_min = inputs.room.minimum(inputs.now, window, MIN_COVERAGE)
        if room_min is None:
            return self._none("reason_window_filling", {"minutes": params.overheat_window_minutes}), False
        placeholders = {
            "room_min": _round(room_min),
            "threshold": params.overheat_off_above,
            "minutes": params.overheat_window_minutes,
        }
        if room_min <= params.overheat_off_above:
            return self._none("reason_overheat_room_ok", placeholders), False
        if snapshot.outdoor < params.overheat_outdoor_min:
            return self._none(
                "reason_overheat_outdoor_cold",
                {"outdoor": _round(snapshot.outdoor), "minimum": params.overheat_outdoor_min},
            ), False
        run = snapshot.run_seconds
        if not snapshot.compressor_running or run is None or run < params.overheat_min_runtime_minutes * MINUTE:
            return self._none(
                "reason_overheat_short_run",
                {"run": _round((run or 0) / MINUTE, 0), "minimum": params.overheat_min_runtime_minutes},
            ), False
        if snapshot.compressor_freq > params.overheat_max_freq:
            return self._none(
                "reason_overheat_high_freq",
                {"freq": _round(snapshot.compressor_freq, 0), "maximum": params.overheat_max_freq},
            ), False
        return (
            Proposal(
                Actuator.MAIN_SWITCH,
                self.key,
                Priority.PROTECTION,
                False,
                Reason("reason_overheat_off", placeholders),
            ),
            True,
        )

    def _while_paused(self, inputs: Inputs) -> Proposal:
        snapshot = inputs.snapshot
        params = inputs.params
        if self.releasing:
            if snapshot.heatpump_on:
                self._reset()
                return self._none("reason_overheat_released")
            return self._on(self.releasing)
        if snapshot.heatpump_on:
            # switched on by someone else during the pause
            self._reset()
            return self._none("reason_overheat_manual_on")
        why = self._release_reason(inputs)
        if why is None:
            return self._hold_off("reason_overheat_pause", {"below": params.overheat_on_below})
        stopped = snapshot.stopped_seconds
        if stopped is None or stopped < params.overheat_min_pause_minutes * MINUTE:
            return self._hold_off(
                "reason_overheat_min_pause", {"minutes": params.overheat_min_pause_minutes}
            )
        self.releasing = why
        return self._on(why)

    def _release_reason(self, inputs: Inputs) -> Optional[str]:
        params = inputs.params
        now = inputs.now
        if inputs.snapshot.room is None:
            # no reference room: do not leave the heat pump off blind
            return "reason_overheat_on_no_room"
        room_max = inputs.room.maximum(now, params.overheat_on_minutes * MINUTE, MIN_COVERAGE)
        if room_max is not None and room_max < params.overheat_on_below:
            return "reason_overheat_on"
        outdoor_max = inputs.outdoor.maximum(now, OVERHEAT_OUTDOOR_MINUTES * MINUTE, MIN_COVERAGE)
        if outdoor_max is not None and outdoor_max < params.overheat_outdoor_min:
            return "reason_overheat_on_outdoor_cold"
        return None

    def _reset(self) -> None:
        self.paused = False
        self.releasing = None
        self.wanted_off_at = None

    def _hold_off(self, key: str, placeholders: dict) -> Proposal:
        return Proposal(Actuator.MAIN_SWITCH, self.key, Priority.PROTECTION, False, Reason(key, placeholders))

    def _on(self, key: str) -> Proposal:
        return Proposal(Actuator.MAIN_SWITCH, self.key, Priority.PROTECTION, True, Reason(key))

    def _none(self, key: str, placeholders: Optional[dict] = None) -> Proposal:
        return Proposal(
            Actuator.MAIN_SWITCH, self.key, Priority.PROTECTION, None, Reason(key, placeholders or {})
        )


class RunExtensionModule:
    """Raise the shift while the compressor is about to stop and the room is still cold.

    Shutdown is near when the flow stays at least `flow_delta` above its
    target for `near_minutes`. Then, while the compressor runs, the rooms are
    heated and the reference room is below target (or the optional second
    room is below its minimum), the extension starts: shift = base shift +
    offset. It holds until the target is reached (minimum over the window),
    the main switch goes off or the rooms are not heated for a while. The
    target is never above the threshold of the overheat protection.
    """

    key = "run_extension"
    actuators = (Actuator.SHIFT,)

    def __init__(self) -> None:
        self.active = False
        self.reached = False
        self.near_since: Optional[float] = None
        self.not_heating_since: Optional[float] = None

    def export_state(self) -> dict:
        return {}

    def restore_state(self, data: dict, now: float) -> None:
        """Not kept on purpose.

        The extension is a short measure: after a restart it starts from the
        next sign of a shutdown, and shift_base proposes the base shift
        meanwhile (the safe side while the room is warm). Kept, it would hold a
        raised shift until the empty room window had filled again.
        """

    def _target(self, params: ControlParams) -> float:
        return min(params.run_ext_target, params.overheat_off_above)

    def evaluate(self, inputs: Inputs) -> list[Proposal]:
        snapshot = inputs.snapshot
        params = inputs.params
        now = inputs.now
        if snapshot.heating_curve is False:
            self._end()
            return [self._none("reason_direct_mode")]
        missing = [
            name
            for name, value in (
                ("room", snapshot.room),
                ("shift", snapshot.shift),
                ("flow", snapshot.flow_temp),
                ("flow_target", snapshot.flow_target),
                ("compressor", snapshot.compressor_freq),
            )
            if value is None
        ]
        if missing:
            self._end()
            return [self._none("reason_input_unavailable", {"inputs": ", ".join(missing)})]

        heating = snapshot.room_mode == "heating" and not snapshot.dhw_running
        if heating:
            self.not_heating_since = None
        elif self.not_heating_since is None:
            self.not_heating_since = now

        target = self._target(params)
        room = snapshot.room
        second_ok = inputs.has_second_room and snapshot.second_room is not None
        self._update_reached(inputs, target, second_ok)

        if snapshot.flow_temp >= snapshot.flow_target + params.run_ext_flow_delta:
            if self.near_since is None:
                self.near_since = now
        else:
            self.near_since = None

        placeholders = {"room": _round(room), "target": target}
        if self.active:
            if self.reached:
                self._end()
                return [self._none("reason_run_ext_reached", placeholders)]
            if snapshot.heatpump_on is False:
                self._end()
                return [self._none("reason_overheat_switch_off")]
            if (
                self.not_heating_since is not None
                and now - self.not_heating_since >= RUN_EXT_NOT_HEATING_MINUTES * MINUTE
            ):
                self._end()
                return [self._none("reason_not_heating")]
        else:
            start = self._may_start(inputs, target, second_ok)
            if isinstance(start, Proposal):
                return [start]
            self.active = True

        if not heating:
            return [self._none("reason_not_heating")]
        if room > params.overheat_off_above:
            return [self._none("reason_run_ext_too_warm", {"room": _round(room), "threshold": params.overheat_off_above})]
        value = float(round(params.base_shift + params.run_ext_offset))
        value = max(-5.0, min(5.0, value))
        if not snapshot.compressor_running and snapshot.shift < value - 0.01:
            # the compressor stopped before the higher shift was set: writing it
            # now would start the compressor, which is not this module's job
            return [self._none("reason_compressor_idle")]
        if room < target - params.run_ext_start_hysteresis or not second_ok:
            reason = Reason("reason_run_ext_active", {**placeholders, "shift": value})
        else:
            reason = Reason(
                "reason_run_ext_second_room",
                {
                    "second": _round(snapshot.second_room),
                    "minimum": params.run_ext_second_room_min,
                    "shift": value,
                },
            )
        return [Proposal(Actuator.SHIFT, self.key, Priority.COMFORT, value, reason)]

    def _update_reached(self, inputs: Inputs, target: float, second_ok: bool) -> None:
        params = inputs.params
        snapshot = inputs.snapshot
        now = inputs.now
        room_min = inputs.room.minimum(now, params.run_ext_reached_minutes * MINUTE, MIN_COVERAGE)
        second_warm = True
        if second_ok:
            second_min = inputs.second_room.minimum(
                now, params.run_ext_reached_minutes * MINUTE, MIN_COVERAGE
            )
            second_warm = second_min is not None and second_min >= params.run_ext_second_room_min
        if room_min is not None and room_min > target + params.run_ext_end_hysteresis and second_warm:
            self.reached = True
        if snapshot.room < target - params.run_ext_start_hysteresis:
            self.reached = False
        if second_ok and snapshot.second_room < params.run_ext_second_room_min - SECOND_ROOM_RESET_MARGIN:
            self.reached = False

    def _may_start(self, inputs: Inputs, target: float, second_ok: bool) -> Optional[Proposal]:
        snapshot = inputs.snapshot
        params = inputs.params
        room = snapshot.room
        placeholders = {"room": _round(room), "target": target}
        if snapshot.room_mode != "heating" or snapshot.dhw_running:
            return self._none("reason_not_heating")
        if not snapshot.compressor_running:
            return self._none("reason_compressor_idle")
        if snapshot.shift <= -0.5:
            # a negative shift set by hand: flow above target is wanted then
            return self._none("reason_run_ext_negative_shift")
        if self.reached:
            return self._none("reason_run_ext_reached", placeholders)
        room_cold = room < target - params.run_ext_start_hysteresis
        second_cold = (
            second_ok
            and snapshot.second_room < params.run_ext_second_room_min
            and room <= params.overheat_off_above
        )
        if not room_cold and not second_cold:
            return self._none("reason_run_ext_room_warm", placeholders)
        near_for = 0.0 if self.near_since is None else inputs.now - self.near_since
        if self.near_since is None or near_for < params.run_ext_near_minutes * MINUTE:
            return self._none(
                "reason_run_ext_no_shutdown",
                {"delta": params.run_ext_flow_delta, "minutes": params.run_ext_near_minutes},
            )
        return None

    def _end(self) -> None:
        self.active = False

    def _none(self, key: str, placeholders: Optional[dict] = None) -> Proposal:
        return Proposal(Actuator.SHIFT, self.key, Priority.COMFORT, None, Reason(key, placeholders or {}))


MODULE_KEYS = (QuietModeModule.key, OverheatProtectionModule.key, RunExtensionModule.key)
