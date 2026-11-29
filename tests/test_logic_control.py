"""Control modules, arbiters and the write policy (pure logic)."""
from dataclasses import replace

import pytest

from custom_components.aquarea.logic.control.arbiter import MANUAL_MODULE, Arbiter, best
from custom_components.aquarea.logic.control.engine import ControlEngine, build_modules
from custom_components.aquarea.logic.control.model import (
    Actuator,
    ControlSnapshot,
    Priority,
    Proposal,
    QuietSetting,
    Reason,
    same_value,
)
from custom_components.aquarea.logic.control.modules import (
    Inputs,
    OverheatProtectionModule,
    QuietModeModule,
    RunExtensionModule,
    ShiftBaseModule,
    damped_outdoor,
)
from custom_components.aquarea.logic.control.params import NUMBER_SPECS, ControlParams, switch_keys
from custom_components.aquarea.logic.control.policy import WriteState, check_write
from custom_components.aquarea.logic.control.window import SampleWindow

MIN = 60.0
HOUR = 3600.0


def snap(now=0.0, **values):
    """A heat pump heating at minimum speed, online, on the heating curve."""
    base = dict(
        now=now,
        online=True,
        heatpump_on=True,
        compressor_freq=18.0,
        defrosting=False,
        room_mode="heating",
        dhw_running=False,
        heating_curve=True,
        shift=0.0,
        flow_temp=30.0,
        flow_target=30.0,
        outdoor=5.0,
        room=21.0,
        second_room=None,
        quiet=QuietSetting(0, 0, 0),
        run_seconds=3600.0,
        stopped_seconds=None,
    )
    base.update(values)
    return ControlSnapshot(**base)


class Rig:
    """Feeds one module at a steady pace, like the control loop does."""

    def __init__(self, module, params=None, has_second_room=False):
        self.module = module
        self.params = params or ControlParams()
        self.room = SampleWindow(4 * HOUR)
        self.second = SampleWindow(4 * HOUR)
        self.outdoor = SampleWindow(24 * HOUR)
        self.has_second_room = has_second_room

    def at(self, snapshot):
        self.room.add(snapshot.now, snapshot.room)
        self.second.add(snapshot.now, snapshot.second_room)
        self.outdoor.add(snapshot.now, snapshot.outdoor)
        inputs = Inputs(snapshot, self.params, self.room, self.second, self.outdoor, self.has_second_room)
        [proposal] = self.module.evaluate(inputs)
        return proposal

    def run(self, start, end, step=60.0, **values):
        proposal = None
        now = start
        while now <= end:
            proposal = self.at(snap(now, **values))
            now += step
        return proposal


# --- window ---


def test_window_min_max_mean_with_step_hold():
    w = SampleWindow(3600)
    w.add(0, 20.0)
    w.add(600, 22.0)
    assert w.minimum(1200, 600) == 22.0
    assert w.minimum(1200, 1200) == 20.0
    assert w.maximum(1200, 1200) == 22.0
    assert w.mean(1200, 1200) == pytest.approx(21.0)
    assert w.coverage(1200, 1200) == 1.0


def test_window_coverage_after_start_and_gaps():
    w = SampleWindow(3600)
    w.add(1000, 20.0)
    # only 200 s of a 600 s window are known
    assert w.coverage(1200, 600) == pytest.approx(1 / 3)
    assert w.minimum(1200, 600, min_coverage=0.9) is None
    assert w.minimum(1200, 600) == 20.0
    w.add(1200, None)
    w.add(1500, 21.0)
    assert w.coverage(1800, 800) == pytest.approx(500 / 800)
    assert w.maximum(1800, 800) == 21.0


def test_window_drops_old_samples():
    w = SampleWindow(600)
    for t in range(0, 6000, 60):
        w.add(t, float(t))
    assert len(w._samples) <= 12
    assert w.minimum(5940, 600) == 5340.0


def test_window_clock_going_back_starts_again():
    w = SampleWindow(3600)
    w.add(1000, 20.0)
    # back in time with the same value: no sample may stay in the future
    w.add(400, 20.0)
    assert w.coverage(700, 300) == pytest.approx(1.0)
    assert w.minimum(700, 300) == 20.0
    w.add(300, 21.0)
    assert w.minimum(600, 300) == 21.0


def test_window_repeated_value_adds_nothing():
    w = SampleWindow(600)
    w.add(0, 1.0)
    w.add(60, 1.0)
    assert len(w._samples) == 1


# --- params ---


def test_every_parameter_has_an_entity_spec():
    keys = set(ControlParams().as_dict())
    assert keys == {s.key for s in NUMBER_SPECS} | set(switch_keys())
    for spec in NUMBER_SPECS:
        default = getattr(ControlParams(), spec.key)
        assert spec.minimum <= default <= spec.maximum, spec.key


def test_params_update():
    params = ControlParams()
    params.update("quiet_band_low", "4.5")
    params.update("quiet_time_blocks", 1)
    assert params.quiet_band_low == 4.5 and params.quiet_time_blocks is True
    with pytest.raises(AttributeError):
        params.update("nope", 1)


# --- quiet mode ---


def quiet_rig(**params):
    return Rig(QuietModeModule(), ControlParams(**params))


@pytest.mark.parametrize(
    ("outdoor", "level"), [(-5.0, 0), (2.9, 0), (3.0, 1), (7.9, 1), (8.0, 3), (15.0, 3)]
)
def test_quiet_level_by_band(outdoor, level):
    p = quiet_rig().at(snap(outdoor=outdoor))
    assert p.value == QuietSetting(level, int(level > 0), int(level > 0))
    assert p.priority is Priority.EFFICIENCY


def test_quiet_hysteresis_keeps_level():
    rig = quiet_rig()
    assert rig.at(snap(0, outdoor=8.5)).value.level == 3
    # down within the hysteresis: the damped value is the minimum, the band holds
    assert rig.at(snap(60, outdoor=7.2)).value.level == 3
    assert rig.at(snap(120, outdoor=6.9)).value.level == 1
    # rising again needs the full threshold
    assert rig.at(snap(10 * HOUR, outdoor=7.5)).value.level == 1


def test_quiet_hysteresis_at_low_band():
    rig = quiet_rig()
    assert rig.at(snap(0, outdoor=3.5)).value.level == 1
    assert rig.at(snap(60, outdoor=2.2)).value.level == 1
    assert rig.at(snap(120, outdoor=1.9)).value.level == 0


def test_damped_outdoor_is_lower_of_mean_and_minimum():
    rig = quiet_rig()
    rig.at(snap(0, outdoor=2.0))
    rig.at(snap(1 * HOUR, outdoor=10.0))
    s = snap(2 * HOUR, outdoor=10.0)
    rig.outdoor.add(s.now, s.outdoor)
    inputs = Inputs(s, rig.params, rig.room, rig.second, rig.outdoor)
    # minimum over 3 h is 2.0, mean over 6 h (partly filled) is 6.0
    assert damped_outdoor(inputs) == pytest.approx(2.0)
    # a cold spell lowers it at once, a warm spell only after the minimum window
    s = snap(4 * HOUR, outdoor=10.0)
    rig.outdoor.add(s.now, s.outdoor)
    inputs = Inputs(s, rig.params, rig.room, rig.second, rig.outdoor)
    assert damped_outdoor(inputs) == pytest.approx((2.0 * 1 + 10.0 * 3) / 4)


def test_quiet_without_outdoor_or_mode_has_no_opinion():
    rig = quiet_rig()
    assert rig.at(snap(outdoor=None)).value is None
    assert rig.at(snap(outdoor=None)).reason.key == "reason_outdoor_unavailable"
    assert rig.at(snap(room_mode=None)).value is None


def test_quiet_leaves_the_level_alone_while_the_time_program_is_on():
    rig = quiet_rig()
    # heating at an outdoor temperature that would give a level, and cooling
    for values in ({"outdoor": 3.0}, {"room_mode": "cooling"}, {"outdoor": None}):
        p = rig.at(snap(quiet_schedule=True, **values))
        assert p.value is None and p.reason.key == "reason_quiet_schedule_on"
    # off or not reported (older firmware, topic missing): as without the program
    assert rig.at(snap(outdoor=3.0, quiet_schedule=False)).value is not None
    assert rig.at(snap(outdoor=3.0, quiet_schedule=None)).value is not None


def test_quiet_cooling_uses_fixed_level():
    p = quiet_rig(quiet_cooling_level=2).at(snap(room_mode="cooling", outdoor=30.0))
    assert p.value == QuietSetting(2, 1, 1)


def test_quiet_uncoupled_leaves_priority_alone():
    p = quiet_rig(quiet_couple_priority=False).at(snap(outdoor=5.0))
    assert p.value == QuietSetting(1)
    assert p.value.matches(QuietSetting(1, 0, 0))


def test_quiet_time_blocks_alternate_per_block():
    rig = quiet_rig(quiet_time_blocks=True, quiet_block_hours=4)
    block = 4 * HOUR
    # block 0 (even): level 0, block 1 (odd): low level
    assert rig.at(snap(10, outdoor=5.0)).value.level == 0
    p = rig.at(snap(block + 10, outdoor=5.0))
    assert p.value == QuietSetting(1, 1, 1)
    assert p.reason.key == "reason_quiet_block" and p.reason.placeholders["block"] == 1
    assert rig.at(snap(2 * block + 10, outdoor=5.0)).value.level == 0
    # outside the low band the blocks do not apply
    rig = quiet_rig(quiet_time_blocks=True, quiet_block_hours=4)
    assert rig.at(snap(block + 10, outdoor=12.0)).value.level == 3


# --- overheat protection ---


def overheat_rig(**params):
    return Rig(OverheatProtectionModule(), ControlParams(**params))


def test_overheat_wants_off_after_full_window_above_threshold():
    rig = overheat_rig()
    # a full window must be covered: a single warm reading is not enough
    assert rig.at(snap(0, room=23.5)).value is None
    assert rig.at(snap(0, room=23.5)).reason.key == "reason_window_filling"
    p = rig.run(60, 10 * MIN, room=23.5)
    assert p.value is False
    assert p.priority is Priority.PROTECTION
    assert p.reason.key == "reason_overheat_off"


def test_overheat_room_dip_in_window_blocks():
    rig = overheat_rig()
    rig.run(0, 5 * MIN, room=23.5)
    rig.at(snap(6 * MIN, room=22.9))
    p = rig.run(7 * MIN, 12 * MIN, room=23.5)
    assert p.value is None and p.reason.key == "reason_overheat_room_ok"
    assert rig.run(13 * MIN, 20 * MIN, room=23.5).value is False


@pytest.mark.parametrize(
    ("values", "key"),
    [
        ({"compressor_freq": 30.0}, "reason_overheat_high_freq"),
        ({"run_seconds": 10 * MIN}, "reason_overheat_short_run"),
        ({"compressor_freq": 0.0, "run_seconds": None}, "reason_overheat_short_run"),
        ({"defrosting": True}, "reason_defrost"),
        ({"online": False}, "reason_offline"),
        ({"room_mode": "cooling"}, "reason_not_heating"),
        ({"dhw_running": True}, "reason_not_heating"),
        ({"outdoor": -3.0}, "reason_overheat_outdoor_cold"),
        ({"compressor_freq": None}, "reason_input_unavailable"),
    ],
)
def test_overheat_conditions_block(values, key):
    rig = overheat_rig()
    p = rig.run(0, 15 * MIN, room=23.5, **values)
    assert p.value is None
    assert p.reason.key == key


def test_overheat_room_sensor_unavailable_gives_no_opinion():
    rig = overheat_rig()
    rig.run(0, 15 * MIN, room=23.5)
    p = rig.at(snap(16 * MIN, room=None))
    assert p.value is None


def test_overheat_never_applied_does_not_stick():
    """Shadow mode: the switch never goes off; the module must let go when the room cools."""
    rig = overheat_rig()
    assert rig.run(0, 15 * MIN, room=23.5).value is False
    p = rig.run(16 * MIN, 30 * MIN, room=22.0)
    assert p.value is None
    assert rig.module.paused is False


def test_overheat_pause_and_release():
    rig = overheat_rig()
    assert rig.run(0, 15 * MIN, room=23.5).value is False
    # the switch goes off: the pause is held
    p = rig.at(snap(16 * MIN, room=23.4, heatpump_on=False, compressor_freq=0.0, run_seconds=None, stopped_seconds=0))
    assert rig.module.paused and p.value is False
    off = dict(heatpump_on=False, compressor_freq=0.0, run_seconds=None)
    # room cooling, not yet long enough below the threshold
    p = rig.run(17 * MIN, 30 * MIN, room=20.5, stopped_seconds=600, **off)
    assert p.value is False and p.reason.key == "reason_overheat_pause"
    p = rig.run(31 * MIN, 40 * MIN, room=20.5, stopped_seconds=1500, **off)
    assert p.value is True and p.reason.key == "reason_overheat_on"
    # keeps proposing on until the switch is seen on
    assert rig.at(snap(41 * MIN, room=20.5, stopped_seconds=1560, **off)).value is True
    p = rig.at(snap(42 * MIN, room=20.5, run_seconds=0))
    assert p.value is None and not rig.module.paused


def test_overheat_waits_for_min_pause():
    rig = overheat_rig(overheat_min_pause_minutes=30)
    rig.run(0, 15 * MIN, room=23.5)
    off = dict(heatpump_on=False, compressor_freq=0.0, run_seconds=None)
    rig.at(snap(16 * MIN, room=23.0, stopped_seconds=0, **off))
    p = rig.run(17 * MIN, 40 * MIN, room=20.0, stopped_seconds=20 * MIN, **off)
    assert p.value is False and p.reason.key == "reason_overheat_min_pause"
    p = rig.at(snap(41 * MIN, room=20.0, stopped_seconds=31 * MIN, **off))
    assert p.value is True


def test_overheat_release_without_room_sensor_and_when_cold_outside():
    off = dict(heatpump_on=False, compressor_freq=0.0, run_seconds=None, stopped_seconds=3600)
    rig = overheat_rig()
    rig.run(0, 15 * MIN, room=23.5)
    rig.at(snap(16 * MIN, room=23.4, **off))
    p = rig.at(snap(17 * MIN, room=None, **off))
    assert p.value is True and p.reason.key == "reason_overheat_on_no_room"

    rig = overheat_rig()
    rig.run(0, 15 * MIN, room=23.5)
    rig.at(snap(16 * MIN, room=23.4, **off))
    p = rig.run(17 * MIN, 30 * MIN, room=23.4, outdoor=-2.0, **off)
    assert p.value is True and p.reason.key == "reason_overheat_on_outdoor_cold"


def test_overheat_manual_on_ends_pause():
    rig = overheat_rig()
    rig.run(0, 15 * MIN, room=23.5)
    rig.at(snap(16 * MIN, room=23.4, heatpump_on=False, compressor_freq=0.0, run_seconds=None))
    p = rig.at(snap(17 * MIN, room=23.4, compressor_freq=0.0, run_seconds=None))
    assert p.value is None and p.reason.key == "reason_overheat_manual_on"
    assert not rig.module.paused


def test_overheat_switch_off_long_after_is_no_pause():
    rig = overheat_rig()
    rig.run(0, 15 * MIN, room=23.5)
    rig.run(16 * MIN, 60 * MIN, room=22.0)
    rig.at(snap(61 * MIN, room=22.0, heatpump_on=False, compressor_freq=0.0))
    assert not rig.module.paused


# --- run extension ---


def ext_rig(has_second_room=False, **params):
    return Rig(RunExtensionModule(), ControlParams(**params), has_second_room)


NEAR = dict(flow_temp=33.0, flow_target=30.0)


def test_run_extension_starts_when_shutdown_is_near():
    rig = ext_rig()
    # flow high, but not yet for the duration
    p = rig.at(snap(0, room=20.5, **NEAR))
    assert p.value is None and p.reason.key == "reason_run_ext_no_shutdown"
    p = rig.at(snap(60, room=20.5, **NEAR))
    assert p.value == 1.0 and p.priority is Priority.COMFORT


def test_run_extension_needs_flow_delta():
    rig = ext_rig()
    p = rig.run(0, 10 * MIN, room=20.5, flow_temp=31.9, flow_target=30.0)
    assert p.value is None


def test_run_extension_holds_until_target_reached_over_window():
    rig = ext_rig()
    rig.run(0, 60, room=20.5, **NEAR)
    # the flow difference falls with the higher shift: the extension holds
    p = rig.run(2 * MIN, 10 * MIN, room=20.8, flow_temp=31.0, flow_target=31.0)
    assert p.value == 1.0
    # one warm reading does not count, the minimum over 30 min does
    p = rig.run(11 * MIN, 20 * MIN, room=21.2)
    assert p.value == 1.0
    p = rig.run(21 * MIN, 45 * MIN, room=21.2)
    assert p.value is None and p.reason.key == "reason_run_ext_reached"
    assert not rig.module.active
    # no new start while reached
    p = rig.run(46 * MIN, 50 * MIN, room=21.1, **NEAR)
    assert p.value is None


def test_run_extension_does_not_start_with_idle_compressor_or_warm_room():
    rig = ext_rig()
    p = rig.run(0, 5 * MIN, room=20.5, compressor_freq=0.0, **NEAR)
    assert p.value is None and p.reason.key == "reason_compressor_idle"
    rig = ext_rig()
    p = rig.run(0, 5 * MIN, room=21.5, **NEAR)
    assert p.value is None and p.reason.key == "reason_run_ext_room_warm"
    rig = ext_rig()
    p = rig.run(0, 5 * MIN, room=20.5, shift=-2.0, **NEAR)
    assert p.reason.key == "reason_run_ext_negative_shift"


def test_run_extension_never_applied_with_compressor_stopping():
    """Shadow mode: the shift stays at the base; when the compressor stops, no idle write is asked for."""
    rig = ext_rig()
    assert rig.run(0, 60, room=20.5, **NEAR).value == 1.0
    s = snap(120, room=20.5, compressor_freq=0.0, run_seconds=None, stopped_seconds=60, **NEAR)
    p = rig.at(s)
    assert p.value is None and p.reason.key == "reason_compressor_idle"
    # with only the base shift left, no write happens on the idle compressor
    v = check_write(Actuator.SHIFT, 0.0, s, WriteState(decided=0.0, decided_since=-3600), ControlParams())
    assert v.write is False and v.reason.key == "write_same_value"
    # once the shift was set, it is kept while the compressor stands (no write needed)
    rig = ext_rig()
    rig.run(0, 60, room=20.5, **NEAR)
    p = rig.at(snap(120, room=20.5, shift=1.0, compressor_freq=0.0, run_seconds=None, **NEAR))
    assert p.value == 1.0
    # and an extension that is still active proposes again when the compressor runs
    rig = ext_rig()
    rig.run(0, 60, room=20.5, **NEAR)
    rig.at(snap(120, room=20.5, compressor_freq=0.0, **NEAR))
    assert rig.at(snap(180, room=20.5, **NEAR)).value == 1.0


def test_run_extension_second_room():
    rig = ext_rig(has_second_room=True)
    # reference room at target, second room too cold: extension starts
    p = rig.run(0, 5 * MIN, room=21.2, second_room=19.5, **NEAR)
    assert p.value == 1.0
    assert p.reason.key == "reason_run_ext_second_room"
    # reference room warm over the window, second room still cold: holds
    p = rig.run(6 * MIN, 40 * MIN, room=21.2, second_room=19.5)
    assert p.value == 1.0
    p = rig.run(41 * MIN, 75 * MIN, room=21.2, second_room=20.1)
    assert p.value is None and p.reason.key == "reason_run_ext_reached"


def test_run_extension_capped_by_overheat_threshold():
    rig = ext_rig(run_ext_target=24.0, overheat_off_above=22.0)
    p = rig.run(0, 5 * MIN, room=21.5, **NEAR)
    assert p.value == 1.0
    assert p.reason.placeholders["target"] == 22.0
    p = rig.at(snap(6 * MIN, room=22.5))
    assert p.value is None and p.reason.key == "reason_run_ext_too_warm"


def test_run_extension_ends_when_switched_off_or_not_heating():
    rig = ext_rig()
    rig.run(0, 60, room=20.5, **NEAR)
    p = rig.at(snap(120, room=20.5, heatpump_on=False))
    assert p.value is None and not rig.module.active
    rig = ext_rig()
    rig.run(0, 60, room=20.5, **NEAR)
    assert rig.run(120, 20 * MIN, room=20.5, room_mode="cooling").value is None
    rig.run(21 * MIN, 32 * MIN, room=20.5, room_mode="cooling")
    assert not rig.module.active


def test_run_extension_sensor_unavailable_and_direct_mode():
    rig = ext_rig()
    rig.run(0, 60, room=20.5, **NEAR)
    p = rig.at(snap(120, room=None, **NEAR))
    assert p.value is None and p.reason.key == "reason_input_unavailable"
    p = rig.at(snap(180, room=20.5, heating_curve=False, **NEAR))
    assert p.value is None and p.reason.key == "reason_direct_mode"


def test_run_extension_offset_on_base_shift():
    p = ext_rig(base_shift=-1, run_ext_offset=2).run(0, 60, room=20.5, **NEAR)
    assert p.value == 1.0


# --- arbiter ---


def prop(module, priority, value, actuator=Actuator.SHIFT):
    return Proposal(actuator, module, priority, value, Reason("r"))


def test_best_follows_priority_order_and_first_on_tie():
    proposals = [
        prop("base", Priority.BASE, 0.0),
        prop("comfort", Priority.COMFORT, 1.0),
        prop("none", Priority.SAFETY, None),
        prop("eff", Priority.EFFICIENCY, -1.0),
        prop("comfort2", Priority.COMFORT, 2.0),
    ]
    assert best(proposals).module == "comfort"
    proposals.append(prop("protect", Priority.PROTECTION, -2.0))
    assert best(proposals).module == "protect"
    proposals.append(prop("safe", Priority.SAFETY, 3.0))
    assert best(proposals).module == "safe"
    assert best([prop("none", Priority.SAFETY, None)]) is None


def test_arbiter_manual_override_holds_and_expires():
    params = ControlParams(manual_hold_minutes=60)
    arbiter = Arbiter(Actuator.SHIFT)
    proposals = [prop("run_extension", Priority.COMFORT, 1.0)]
    d = arbiter.decide(snap(0, shift=0.0), proposals, params)
    assert d.value == 1.0 and d.module == "run_extension"
    # someone sets -2 by hand
    d = arbiter.decide(snap(60, shift=-2.0), proposals, params)
    assert d.module == MANUAL_MODULE and d.priority is Priority.MANUAL
    assert d.value == -2.0
    assert d.module_value == 1.0 and d.module_name == "run_extension"
    assert d.override_until == 60 + 3600
    assert d.write.write is False and d.write.reason.key == "write_same_value"
    d = arbiter.decide(snap(3700, shift=-2.0), proposals, params)
    assert d.module == "run_extension"


def test_arbiter_own_write_is_no_override():
    params = ControlParams()
    arbiter = Arbiter(Actuator.SHIFT)
    proposals = [prop("run_extension", Priority.COMFORT, 1.0)]
    arbiter.decide(snap(0, shift=0.0), proposals, params)
    arbiter.note_write(10, 1.0)
    d = arbiter.decide(snap(30, shift=1.0), proposals, params)
    assert d.module == "run_extension"


def test_arbiter_first_value_is_baseline_and_zero_hold_disables_override():
    arbiter = Arbiter(Actuator.SHIFT)
    proposals = [prop("base", Priority.BASE, 0.0)]
    assert arbiter.decide(snap(0, shift=3.0), proposals, ControlParams()).module == "base"
    params = ControlParams(manual_hold_minutes=0)
    assert arbiter.decide(snap(60, shift=2.0), proposals, params).module == "base"


def test_arbiter_quiet_override_on_any_part():
    arbiter = Arbiter(Actuator.QUIET)
    proposals = [prop("quiet_mode", Priority.EFFICIENCY, QuietSetting(1, 1, 1), Actuator.QUIET)]
    arbiter.decide(snap(0, quiet=QuietSetting(1, 1, 1)), proposals, ControlParams())
    d = arbiter.decide(snap(60, quiet=QuietSetting(1, 0, 1)), proposals, ControlParams())
    assert d.module == MANUAL_MODULE


def test_arbiter_quiet_part_arriving_later_is_no_override():
    arbiter = Arbiter(Actuator.QUIET)
    proposals = [prop("quiet_mode", Priority.EFFICIENCY, QuietSetting(1, 1, 1), Actuator.QUIET)]
    arbiter.decide(snap(0, quiet=QuietSetting(0)), proposals, ControlParams())
    d = arbiter.decide(snap(60, quiet=QuietSetting(0, 0, 0)), proposals, ControlParams())
    assert d.module == "quiet_mode"


def test_quiet_part_not_reported_by_the_heat_pump():
    """A missing priority topic: no endless write, and turning unknown is no change by hand."""
    wanted = QuietSetting(1, 1, 1)
    actual = QuietSetting(1, None, None)
    assert same_value(wanted, actual)
    state = WriteState(decided=wanted, decided_since=-3600)
    v = check_write(Actuator.QUIET, wanted, snap(quiet=actual), state, ControlParams())
    assert v.write is False and v.reason.key == "write_same_value"
    # the level still counts
    v = check_write(Actuator.QUIET, wanted, snap(quiet=QuietSetting(0, None, None)), state, ControlParams())
    assert v.write is True
    arbiter = Arbiter(Actuator.QUIET)
    proposals = [prop("quiet_mode", Priority.EFFICIENCY, wanted, Actuator.QUIET)]
    arbiter.decide(snap(0, quiet=QuietSetting(1, 1, 1)), proposals, ControlParams())
    d = arbiter.decide(snap(60, quiet=QuietSetting(1, None, None)), proposals, ControlParams())
    assert d.module == "quiet_mode"
    # a change of the level is one
    d = arbiter.decide(snap(120, quiet=QuietSetting(2, None, None)), proposals, ControlParams())
    assert d.module == MANUAL_MODULE


def test_arbiter_no_opinion():
    d = Arbiter(Actuator.MAIN_SWITCH).decide(snap(), [prop("x", Priority.PROTECTION, None, Actuator.MAIN_SWITCH)], ControlParams())
    assert d.value is None and d.reason.key == "reason_no_opinion"
    assert d.write.write is False


# --- write policy ---


def verdict(actuator, value, snapshot, state=None, **params):
    return check_write(actuator, value, snapshot, state or WriteState(), ControlParams(**params))


def test_policy_blocks_offline_defrost_and_same_value():
    assert verdict(Actuator.SHIFT, 1.0, snap(online=False)).reason.key == "write_offline"
    assert verdict(Actuator.SHIFT, 1.0, snap(online=None)).reason.key == "write_offline"
    assert verdict(Actuator.SHIFT, 1.0, snap(defrosting=True)).reason.key == "write_defrost"
    assert verdict(Actuator.SHIFT, 0.0, snap(shift=0.0)).reason.key == "write_same_value"
    assert verdict(Actuator.SHIFT, 1.0, snap(shift=None)).reason.key == "write_actual_unknown"
    assert verdict(Actuator.SHIFT, 1.0, snap(heating_curve=False)).reason.key == "write_direct_mode"


def test_policy_shift_increase_at_once_even_idle():
    v = verdict(Actuator.SHIFT, 1.0, snap(shift=0.0, compressor_freq=0.0))
    assert v.write is True


def test_policy_shift_decrease_only_while_compressor_runs():
    state = WriteState(decided=0.0, decided_since=-3600)
    v = verdict(Actuator.SHIFT, 0.0, snap(shift=1.0, compressor_freq=0.0), state)
    assert v.write is False and v.reason.key == "write_shift_decrease_idle"
    v = verdict(Actuator.SHIFT, 0.0, snap(shift=1.0), state)
    assert v.write is True
    v = verdict(
        Actuator.SHIFT, 0.0, snap(shift=1.0, compressor_freq=0.0), state,
        shift_decrease_needs_compressor=False,
    )
    assert v.write is True


def test_policy_settle_time_and_min_interval():
    state = WriteState()
    on = snap(0, heatpump_on=True)
    assert check_write(Actuator.MAIN_SWITCH, False, on, state, ControlParams()).reason.key == "write_settling"
    later = replace(on, now=5 * MIN)
    assert check_write(Actuator.MAIN_SWITCH, False, later, state, ControlParams()).write is True
    state.last_write_at = 4 * MIN
    v = check_write(Actuator.MAIN_SWITCH, False, later, state, ControlParams())
    assert v.reason.key == "write_min_interval"
    # a changed decision starts the settle time again
    q = snap(10 * MIN, quiet=QuietSetting(0, 0, 0))
    assert check_write(Actuator.QUIET, QuietSetting(1, 1, 1), q, state, ControlParams()).reason.key == "write_settling"


def test_policy_clock_going_back_blocks_for_one_interval_only():
    # written at 10:00, then the clock is set back by an hour
    state = WriteState(last_write_at=600 * MIN, decided=False, decided_since=600 * MIN)
    back = snap(540 * MIN, heatpump_on=True)
    v = check_write(Actuator.MAIN_SWITCH, False, back, state, ControlParams())
    # not "settled" and not "min interval" for the whole hour, but counted from now
    assert v.reason.key in ("write_settling", "write_min_interval")
    assert state.last_write_at == 540 * MIN and state.decided_since == 540 * MIN
    later = replace(back, now=546 * MIN)
    assert check_write(Actuator.MAIN_SWITCH, False, later, state, ControlParams()).write is True


def test_same_value():
    assert same_value(1.0, 1.004)
    assert not same_value(1.0, None)
    assert same_value(False, False) and not same_value(True, False)
    assert same_value(QuietSetting(1), QuietSetting(1, 0, 1))
    assert not same_value(QuietSetting(1, 1, 1), QuietSetting(4, 1, 1))


# --- engine ---


def test_build_modules_order_and_base_shift():
    keys = [m.key for m in build_modules({"quiet_mode", "run_extension", "overheat_protection"})]
    assert keys == ["overheat_protection", "run_extension", "quiet_mode", "shift_base"]
    assert [m.key for m in build_modules({"quiet_mode"})] == ["quiet_mode"]
    assert build_modules(set()) == []


def test_engine_decides_each_used_actuator_and_logs_changes():
    engine = ControlEngine(ControlParams(), {"quiet_mode", "run_extension", "overheat_protection"})
    assert engine.actuators == [Actuator.SHIFT, Actuator.MAIN_SWITCH, Actuator.QUIET]
    decisions = engine.evaluate(snap(0, outdoor=5.0))
    assert decisions[Actuator.QUIET].value == QuietSetting(1, 1, 1)
    assert decisions[Actuator.SHIFT].value == 0.0
    assert decisions[Actuator.SHIFT].module == "shift_base"
    assert decisions[Actuator.MAIN_SWITCH].value is None
    logged = len(engine.log)
    assert logged == 3
    engine.evaluate(snap(60, outdoor=5.0))
    assert len(engine.log) == logged
    # the run extension outranks the base shift
    engine.evaluate(snap(120, room=20.0, **NEAR))
    d = engine.evaluate(snap(180, room=20.0, **NEAR))[Actuator.SHIFT]
    assert d.value == 1.0 and d.module == "run_extension"
    assert {p.module for p in d.proposals} == {"run_extension", "shift_base"}


def test_engine_overheat_outranks_nothing_on_other_actuators():
    engine = ControlEngine(ControlParams(), {"overheat_protection"})
    assert engine.actuators == [Actuator.MAIN_SWITCH]
    d = None
    for t in range(0, 16 * 60, 60):
        d = engine.evaluate(snap(t, room=24.0))
    assert d[Actuator.MAIN_SWITCH].value is False


def test_shift_base_in_direct_mode():
    rig = Rig(ShiftBaseModule())
    assert rig.at(snap(heating_curve=False)).value is None
    assert rig.at(snap()).value == 0.0


# --- state over a restart ---


def _paused_overheat_rig(**params):
    rig = overheat_rig(**params)
    rig.run(0, 15 * MIN, room=23.5)
    rig.at(snap(16 * MIN, room=23.4, heatpump_on=False, compressor_freq=0.0, run_seconds=None, stopped_seconds=0))
    assert rig.module.paused
    return rig


OFF = dict(heatpump_on=False, compressor_freq=0.0, run_seconds=None)


def test_a_lost_overheat_pause_would_leave_the_heat_pump_off():
    # why the pause is kept: a fresh module sees the switch off and has no opinion, for ever
    fresh = overheat_rig()
    p = fresh.run(10 * HOUR, 10 * HOUR + 40 * MIN, room=20.0, stopped_seconds=3600, **OFF)
    assert p.value is None


def test_an_old_overheat_pause_is_restored_and_ends_by_itself():
    state = _paused_overheat_rig().module.export_state()
    module = OverheatProtectionModule()
    module.restore_state(state, 10 * HOUR)
    assert module.paused
    rig = Rig(module)
    start = 10 * HOUR
    # the room window is empty after a restart: it holds a little longer, even in a cold room
    p = rig.at(snap(start, room=20.0, stopped_seconds=3600, **OFF))
    assert p.value is False and p.reason.key == "reason_overheat_pause"
    # once the window has filled with a cold room, the pause is released
    p = rig.run(start + MIN, start + 20 * MIN, room=20.0, stopped_seconds=3600, **OFF)
    assert p.value is True and p.reason.key == "reason_overheat_on"


def test_a_restored_overheat_pause_ends_when_the_switch_was_turned_on_meanwhile():
    state = _paused_overheat_rig().module.export_state()
    module = OverheatProtectionModule()
    module.restore_state(state, 10 * HOUR)
    p = Rig(module).at(snap(10 * HOUR, room=22.0, heatpump_on=True, run_seconds=60))
    assert p.value is None and not module.paused


def test_a_restored_release_keeps_proposing_on_until_the_switch_is_seen_on():
    rig = _paused_overheat_rig()
    rig.run(17 * MIN, 40 * MIN, room=20.0, stopped_seconds=3600, **OFF)
    assert rig.module.releasing
    module = OverheatProtectionModule()
    module.restore_state(rig.module.export_state(), 3 * HOUR)
    assert Rig(module).at(snap(3 * HOUR, room=20.0, stopped_seconds=3600, **OFF)).value is True


def test_state_with_wrong_types_and_future_times_is_ignored():
    module = OverheatProtectionModule()
    module.restore_state({"paused": "yes", "releasing": 5, "wanted_off_at": "now"}, 1000.0)
    assert module.paused is False and module.releasing is None and module.wanted_off_at is None
    module.restore_state({"paused": True, "releasing": "reason_nonsense", "wanted_off_at": 5000.0}, 1000.0)
    # a pause with an unknown release reason is a pause that was not releasing; a time in the future is dropped
    assert module.paused is True and module.releasing is None and module.wanted_off_at is None
    module.restore_state({"wanted_off_at": float("nan")}, 1000.0)
    assert module.wanted_off_at is None
    module.restore_state({"wanted_off_at": 900.0}, 1000.0)
    assert module.wanted_off_at == 900.0
    quiet = QuietModeModule()
    for bad in (3, -1, "1", None, True, 1.5, float("inf")):
        quiet.restore_state({"band": bad}, 0.0)
        assert quiet.band == 0
    quiet.restore_state({"band": 2}, 0.0)
    assert quiet.band == 2


def test_quiet_band_is_kept_so_a_restart_does_not_flip_inside_the_hysteresis():
    params = ControlParams()
    inside = params.quiet_band_low - params.quiet_hysteresis / 2
    first = quiet_rig()
    assert first.at(snap(0, outdoor=params.quiet_band_low + 1)).value.level > 0
    state = first.module.export_state()
    again = quiet_rig()
    again.module.restore_state(state, 0.0)
    assert again.at(snap(0, outdoor=inside)).value.level > 0
    # a module without the saved state falls to off at the same temperature
    assert quiet_rig().at(snap(0, outdoor=inside)).value.level == 0


def test_arbiter_keeps_a_hold_by_hand_capped_and_the_last_write_time():
    params = ControlParams()
    hold = params.manual_hold_minutes * MIN
    arbiter = Arbiter(Actuator.SHIFT)
    arbiter.restore_state({"override_until": 3000.0, "last_write_at": 900.0}, 1000.0, params)
    assert arbiter.override_until == 3000.0 and arbiter.write_state.last_write_at == 900.0
    # a hold that runs far into the future (the clock went back) is cut to one hold time
    arbiter.override_until = None
    arbiter.restore_state({"override_until": 1000.0 + 100 * hold, "last_write_at": 2000.0}, 1000.0, params)
    assert arbiter.override_until == 1000.0 + hold
    assert arbiter.write_state.last_write_at is None
    # a hold that is over is gone
    arbiter.override_until = None
    arbiter.restore_state({"override_until": 999.0}, 1000.0, params)
    assert arbiter.override_until is None


def test_a_restored_hold_by_hand_keeps_the_value_the_heat_pump_has():
    arbiter = Arbiter(Actuator.SHIFT)
    arbiter.restore_state({"override_until": 10 * HOUR}, 9 * HOUR, ControlParams())
    proposals = [prop("shift_base", Priority.BASE, 0.0)]
    d = arbiter.decide(snap(9 * HOUR, shift=2.0), proposals, ControlParams())
    assert d.module == MANUAL_MODULE and d.value == 2.0


def test_engine_state_round_trip_through_json():
    import json

    engine = ControlEngine(ControlParams(), {"overheat_protection", "quiet_mode", "run_extension"})
    engine.modules[0].restore_state({"paused": True, "releasing": "reason_overheat_on"}, 0.0)
    engine.arbiters[Actuator.SHIFT].override_until = 3000.0
    saved = json.loads(json.dumps(engine.export_state(1000.0)))
    assert saved["version"] == 1 and saved["saved_at"] == 1000.0
    other = ControlEngine(ControlParams(), {"overheat_protection", "quiet_mode", "run_extension"})
    other.restore_state(saved, 1000.0)
    overheat = next(m for m in other.modules if m.key == "overheat_protection")
    assert overheat.paused and overheat.releasing == "reason_overheat_on"
    assert other.arbiters[Actuator.SHIFT].override_until == 3000.0


def test_engine_ignores_unknown_version_garbage_and_disabled_modules():
    engine = ControlEngine(ControlParams(), {"quiet_mode"})
    good = ControlEngine(ControlParams(), {"overheat_protection", "quiet_mode"})
    good.modules[0].paused = True
    state = good.export_state(1000.0)
    # the module that is not enabled here has nothing to receive its state
    engine.restore_state(state, 1000.0)
    for bad in (None, [], "x", 5, {}, {"version": 99, **state}, {"version": 1, "modules": [], "arbiters": 3},
                {"version": 1, "modules": {"quiet_mode": "x"}, "arbiters": {"shift": []}}):
        engine.restore_state(bad, 1000.0)
    assert engine.modules[0].band == 0
    # a state of the run extension is not kept: nothing to restore, nothing to break
    assert RunExtensionModule().export_state() == {}


def test_huge_integers_in_saved_state_do_not_stop_the_restore():
    import json

    engine = ControlEngine(ControlParams(), {"overheat_protection", "quiet_mode"})
    huge = json.loads("1" + "0" * 400)
    assert isinstance(huge, int)
    state = {
        "version": 1,
        "saved_at": 1000.0,
        "modules": {
            "quiet_mode": {"band": huge},
            "overheat_protection": {"paused": True, "releasing": "reason_overheat_on", "wanted_off_at": huge},
        },
        "arbiters": {
            "shift": {"override_until": huge, "last_write_at": huge},
            "main_switch": {"override_until": 3000.0, "last_write_at": 900.0},
        },
    }
    engine.restore_state(state, 1000.0)
    quiet = next(m for m in engine.modules if m.key == "quiet_mode")
    overheat = next(m for m in engine.modules if m.key == "overheat_protection")
    assert quiet.band == 0
    # the valid parts after the bad ones are still taken over
    assert overheat.paused and overheat.releasing == "reason_overheat_on" and overheat.wanted_off_at is None
    assert engine.arbiters[Actuator.SHIFT].override_until is None
    assert engine.arbiters[Actuator.MAIN_SWITCH].override_until == 3000.0


def test_a_part_that_raises_does_not_stop_the_parts_behind_it():
    engine = ControlEngine(ControlParams(), {"overheat_protection", "quiet_mode"})

    def boom(data, now):
        raise RuntimeError("bad")

    engine.modules[0].restore_state = boom
    state = engine.export_state(1000.0)
    state["modules"]["overheat_protection"] = {"paused": True}
    state["modules"]["quiet_mode"] = {"band": 2}
    state["arbiters"]["shift"] = {"last_write_at": 900.0}
    engine.restore_state(state, 1000.0)
    quiet = next(m for m in engine.modules if m.key == "quiet_mode")
    assert quiet.band == 2
    assert engine.arbiters[Actuator.SHIFT].write_state.last_write_at == 900.0
