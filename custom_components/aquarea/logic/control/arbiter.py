"""One arbiter per actuator: picks one proposal by a fixed priority order.

Order: manual override > safety > protection > comfort > efficiency > base.
Within one class the module listed first wins. A change of the actuator
that the control did not write counts as a change by hand and holds the
actuator at that value for the hold time.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .model import Actuator, ControlSnapshot, Priority, Proposal, Reason, Value, same_value
from .params import ControlParams
from .persist import moment_not_after, number
from .policy import WriteState, WriteVerdict, check_write

MINUTE = 60.0
# a readback within this time after a write of the control is its own change
EXPECT_SECONDS = 120.0

MANUAL_MODULE = "manual_override"


@dataclass(frozen=True)
class Decision:
    """The result of one arbiter at one moment."""

    actuator: Actuator
    # None: no module has an opinion, the actuator is left as it is
    value: Optional[Value]
    module: Optional[str]
    priority: Optional[Priority]
    reason: Reason
    proposals: tuple[Proposal, ...]
    write: WriteVerdict
    # what the modules want, without a change by hand
    module_value: Optional[Value] = None
    module_name: Optional[str] = None
    override_until: Optional[float] = None


def best(proposals: list[Proposal]) -> Optional[Proposal]:
    """The proposal with the highest class; the first one on a tie."""
    chosen: Optional[Proposal] = None
    for proposal in proposals:
        if proposal.value is None:
            continue
        if chosen is None or proposal.priority > chosen.priority:
            chosen = proposal
    return chosen


@dataclass
class Arbiter:
    """Decides one actuator."""

    actuator: Actuator
    write_state: WriteState = field(default_factory=WriteState)
    last_actual: Any = None
    override_until: Optional[float] = None
    # a value the control wrote and until when its readback is expected
    expected: Any = None
    expected_until: Optional[float] = None

    def export_state(self) -> dict:
        return {
            "override_until": self.override_until,
            "last_write_at": self.write_state.last_write_at,
        }

    def restore_state(self, data: dict, now: float, params: ControlParams) -> None:
        """Keep a change by hand and the time of the last write over a restart.

        The hold is never longer than the hold time from now, so a clock that
        went back cannot stretch it. The decided value and the expected
        readback are not kept: the settle time and the readback check simply
        start again.
        """
        until = number(data.get("override_until"))
        if until is not None and until > now:
            self.override_until = min(until, now + params.manual_hold_minutes * MINUTE)
        self.write_state.last_write_at = moment_not_after(data.get("last_write_at"), now)

    def observe(self, snapshot: ControlSnapshot, params: ControlParams) -> None:
        """Notice a change of the actuator that the control did not write."""
        actual = snapshot.actual(self.actuator)
        now = snapshot.now
        if actual is None:
            return
        previous = self.last_actual
        self.last_actual = actual
        # a part that was not known before (a topic that came later) is no change
        if previous is None or same_value(previous, actual):
            return
        if (
            self.expected is not None
            and self.expected_until is not None
            and now <= self.expected_until
            and same_value(self.expected, actual)
        ):
            self.expected = None
            return
        hold = params.manual_hold_minutes * MINUTE
        self.override_until = now + hold if hold > 0 else None

    def note_write(self, now: float, value: Value) -> None:
        """The control wrote `value`; its readback is not a change by hand."""
        self.expected = value
        self.expected_until = now + EXPECT_SECONDS
        self.write_state.last_write_at = now

    def decide(
        self, snapshot: ControlSnapshot, proposals: list[Proposal], params: ControlParams
    ) -> Decision:
        self.observe(snapshot, params)
        now = snapshot.now
        top = best(proposals)
        module_value = None if top is None else top.value
        module_name = None if top is None else top.module
        if self.override_until is not None and now >= self.override_until:
            self.override_until = None
        if self.override_until is not None and self.last_actual is not None:
            value = self.last_actual
            verdict = check_write(self.actuator, value, snapshot, self.write_state, params)
            return Decision(
                actuator=self.actuator,
                value=value,
                module=MANUAL_MODULE,
                priority=Priority.MANUAL,
                reason=Reason("reason_manual_override", {"until": self.override_until}),
                proposals=tuple(proposals),
                write=verdict,
                module_value=module_value,
                module_name=module_name,
                override_until=self.override_until,
            )
        if top is None:
            verdict = check_write(self.actuator, None, snapshot, self.write_state, params)
            return Decision(
                actuator=self.actuator,
                value=None,
                module=None,
                priority=None,
                reason=Reason("reason_no_opinion"),
                proposals=tuple(proposals),
                write=verdict,
            )
        verdict = check_write(self.actuator, top.value, snapshot, self.write_state, params)
        return Decision(
            actuator=self.actuator,
            value=top.value,
            module=top.module,
            priority=top.priority,
            reason=top.reason,
            proposals=tuple(proposals),
            write=verdict,
            module_value=module_value,
            module_name=module_name,
        )
