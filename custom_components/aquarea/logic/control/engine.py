"""Runs the enabled modules and the arbiters on each snapshot."""
from __future__ import annotations

import logging
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Optional

from .arbiter import Arbiter, Decision
from .model import Actuator, ControlSnapshot, Proposal, value_as_data
from .modules import (
    HOUR,
    ControlModule,
    Inputs,
    OverheatProtectionModule,
    QuietModeModule,
    RunExtensionModule,
    ShiftBaseModule,
)
from .params import ControlParams
from .persist import STATE_VERSION

_LOGGER = logging.getLogger(__name__)
from .window import SampleWindow

# room windows keep this much history, outdoor windows this much
ROOM_HISTORY = 4 * HOUR
OUTDOOR_HISTORY = 24 * HOUR
LOG_SIZE = 200


@dataclass(frozen=True)
class LogEntry:
    """A decision that differs from the previous one of its actuator."""

    at: float
    actuator: str
    value: Any
    module: Optional[str]
    reason: dict[str, Any]
    write: bool
    write_reason: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "actuator": self.actuator,
            "value": self.value,
            "module": self.module,
            "reason": self.reason,
            "write": self.write,
            "write_reason": self.write_reason,
        }


def build_modules(enabled: Iterable[str]) -> list[ControlModule]:
    """The enabled modules in tie-break order; the base shift comes with the run extension."""
    enabled = set(enabled)
    modules: list[ControlModule] = []
    if OverheatProtectionModule.key in enabled:
        modules.append(OverheatProtectionModule())
    if RunExtensionModule.key in enabled:
        modules.append(RunExtensionModule())
    if QuietModeModule.key in enabled:
        modules.append(QuietModeModule())
    if RunExtensionModule.key in enabled:
        modules.append(ShiftBaseModule())
    return modules


class ControlEngine:
    """Modules, windows and arbiters of one heat pump."""

    def __init__(
        self,
        params: ControlParams,
        enabled: Iterable[str],
        has_second_room: bool = False,
        log_size: int = LOG_SIZE,
    ) -> None:
        self.params = params
        self.modules = build_modules(enabled)
        self.has_second_room = has_second_room
        self.room = SampleWindow(ROOM_HISTORY)
        self.second_room = SampleWindow(ROOM_HISTORY)
        self.outdoor = SampleWindow(OUTDOOR_HISTORY)
        self.arbiters = {actuator: Arbiter(actuator) for actuator in Actuator}
        self.decisions: dict[Actuator, Decision] = {}
        self.log: deque[LogEntry] = deque(maxlen=log_size)

    @property
    def actuators(self) -> list[Actuator]:
        """Actuators that at least one enabled module works on."""
        used = {a for module in self.modules for a in module.actuators}
        return [a for a in Actuator if a in used]

    def export_state(self, now: float) -> dict[str, Any]:
        """What survives a restart, as plain data (see persist.py)."""
        return {
            "version": STATE_VERSION,
            "saved_at": now,
            "modules": {module.key: module.export_state() for module in self.modules},
            "arbiters": {a.value: arbiter.export_state() for a, arbiter in self.arbiters.items()},
        }

    def restore_state(self, data: Any, now: float) -> None:
        """Take saved state back. Unknown, wrong or half-valid data is ignored."""
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            return
        modules = data.get("modules")
        if isinstance(modules, dict):
            for module in self.modules:
                saved = modules.get(module.key)
                if isinstance(saved, dict):
                    self._restore_one(module.key, module.restore_state, saved, now)
        arbiters = data.get("arbiters")
        if isinstance(arbiters, dict):
            for actuator, arbiter in self.arbiters.items():
                saved = arbiters.get(actuator.value)
                if isinstance(saved, dict):
                    self._restore_one(actuator.value, arbiter.restore_state, saved, now, self.params)

    @staticmethod
    def _restore_one(name: str, restore: Any, saved: dict, *args: Any) -> None:
        """One part at a time: a bad part must not stop the parts behind it."""
        try:
            restore(saved, *args)
        except Exception:  # noqa: BLE001 - saved data is not trusted
            _LOGGER.debug("Control state of %s not restored", name, exc_info=True)

    def evaluate(self, snapshot: ControlSnapshot) -> dict[Actuator, Decision]:
        """Run all modules and arbiters; nothing is written."""
        now = snapshot.now
        self.room.add(now, snapshot.room)
        self.second_room.add(now, snapshot.second_room)
        self.outdoor.add(now, snapshot.outdoor)
        inputs = Inputs(
            snapshot=snapshot,
            params=self.params,
            room=self.room,
            second_room=self.second_room,
            outdoor=self.outdoor,
            has_second_room=self.has_second_room,
        )
        proposals: dict[Actuator, list[Proposal]] = {a: [] for a in Actuator}
        for module in self.modules:
            for proposal in module.evaluate(inputs):
                proposals[proposal.actuator].append(proposal)
        decisions: dict[Actuator, Decision] = {}
        for actuator in self.actuators:
            decision = self.arbiters[actuator].decide(snapshot, proposals[actuator], self.params)
            self._log(now, self.decisions.get(actuator), decision)
            decisions[actuator] = decision
        self.decisions = decisions
        return decisions

    def _log(self, now: float, previous: Optional[Decision], decision: Decision) -> None:
        def key(d: Optional[Decision]) -> Any:
            if d is None:
                return None
            return (repr(d.value), d.module, d.reason.key, d.write.write, d.write.reason.key)

        if key(previous) == key(decision):
            return
        self.log.append(
            LogEntry(
                at=now,
                actuator=decision.actuator.value,
                value=value_as_data(decision.value),
                module=decision.module,
                reason=decision.reason.as_dict(),
                write=decision.write.write,
                write_reason=decision.write.reason.as_dict(),
            )
        )
