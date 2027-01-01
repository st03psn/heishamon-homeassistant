"""Command retry mixin for HeishaMon entities."""
from __future__ import annotations
import asyncio
import logging
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

# fired on the Home Assistant bus when the heat pump did not take over a command
EVENT_COMMAND_FAILED = f"{DOMAIN}_command_failed"

_LOGGER = logging.getLogger(__name__)


@dataclass
class PendingCommand:
    """Represents a command awaiting confirmation."""
    expected_value: Any
    sent_at: float
    retry_count: int
    retry_callback: Callable
    tolerance: Optional[float] = None
    received_values: list[Any] = None

    def __post_init__(self):
        """Initialize mutable default values."""
        if self.received_values is None:
            self.received_values = []


def _value_kind(value: Any) -> str:
    """Kind of a reported value: climate and DHW entities report temperatures and modes."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    return "other"


class CommandRetryMixin:
    """Mixin to add command retry capability to HeishaMon entities.

    This mixin provides automatic retry logic for commands that may be dropped
    by HeishaMon when it's busy communicating with the heat pump.

    Usage:
    1. Inherit from this mixin in your entity class
    2. Call register_command() after sending a command via MQTT
    3. Call verify_command_confirmation() when receiving state updates
    4. The mixin handles retries automatically if confirmation not received
    """

    # Constants
    RETRY_TIMEOUT = 10.0  # seconds (base timeout)
    RETRY_JITTER = 2.0    # seconds (total jitter range: ±1 second)
    MAX_RETRIES = 3

    def __init__(self, *args, **kwargs):
        """Initialize the retry mixin."""
        super().__init__(*args, **kwargs)
        self._pending_command: Optional[PendingCommand] = None
        self._retry_task: Optional[asyncio.Task] = None
        self._total_retries: int = 0
        self._failed_commands: int = 0
        self._last_retry_time: Optional[datetime] = None
        # last value reported by the heat pump for each kind of value, never an optimistic one
        self._last_reported: dict[str, Any] = {}

    async def register_command(
        self,
        expected_value: Any,
        retry_callback: Callable,
        tolerance: Optional[float] = None,
    ) -> None:
        """Register a command that needs confirmation.

        Args:
            expected_value: The value we expect to see in the state update
            retry_callback: Async function to call if retry is needed
            tolerance: Optional tolerance for numeric comparisons (e.g., 0.1 for temperature)
        """
        # Check if we're re-registering the same command (e.g., during a retry)
        retry_count = 0
        if self._pending_command is not None:
            if self._values_match(expected_value, self._pending_command.expected_value, tolerance):
                # Same command, preserve retry count to avoid infinite loop
                retry_count = self._pending_command.retry_count
                _LOGGER.debug(
                    f"{self.name}: Re-registering same command (expected: {expected_value}), "
                    f"preserving retry count: {retry_count}"
                )
            else:
                # Different command, supersede the old one
                _LOGGER.debug(
                    f"{self.name}: Superseding pending command (expected: {self._pending_command.expected_value}) "
                    f"with new command (expected: {expected_value})"
                )
            self._cancel_pending_command()

        # Create new pending command
        self._pending_command = PendingCommand(
            expected_value=expected_value,
            sent_at=asyncio.get_event_loop().time(),
            retry_count=retry_count,
            retry_callback=retry_callback,
            tolerance=tolerance,
        )

        _LOGGER.debug(
            f"{self.name}: Registered command expecting value: {expected_value}"
        )

        # Schedule retry with jitter
        await self._schedule_retry()

    def verify_command_confirmation(self, received_value: Any) -> None:
        """Verify if received state update confirms our pending command.

        Args:
            received_value: The value received in the state update
        """
        self._last_reported[_value_kind(received_value)] = received_value

        if self._pending_command is None:
            return

        # Check if values match (with tolerance for numeric values)
        if self._values_match(received_value, self._pending_command.expected_value, self._pending_command.tolerance):
            _LOGGER.debug(
                f"{self.name}: Command confirmed (expected: {self._pending_command.expected_value}, "
                f"received: {received_value}, retries: {self._pending_command.retry_count})"
            )
            self._cancel_pending_command()
            self._clear_command_failure()
        else:
            # Track non-matching value for diagnostic purposes
            self._pending_command.received_values.append(received_value)
            _LOGGER.debug(
                f"{self.name}: Received value {received_value} does not match expected {self._pending_command.expected_value}, "
                f"waiting for confirmation or retry"
            )

    def _already_reported(self, expected_value: Any, tolerance: Optional[float]) -> bool:
        """Check if the last value reported by the heat pump is the expected one."""
        kind = _value_kind(expected_value)
        return kind in self._last_reported and self._values_match(
            self._last_reported[kind], expected_value, tolerance
        )

    def _values_match(self, value1: Any, value2: Any, tolerance: Optional[float]) -> bool:
        """Check if two values match, with optional tolerance for numeric values.

        Args:
            value1: First value to compare
            value2: Second value to compare
            tolerance: Optional tolerance for numeric comparisons

        Returns:
            True if values match (within tolerance if specified)
        """
        if tolerance is not None and isinstance(value1, (int, float)) and isinstance(value2, (int, float)):
            return abs(float(value1) - float(value2)) <= tolerance
        return value1 == value2

    async def _schedule_retry(self) -> None:
        """Schedule a retry after timeout with jitter."""
        if self._retry_task is not None:
            self._retry_task.cancel()

        delay = self._calculate_retry_delay()
        self._retry_task = asyncio.create_task(self._execute_retry(delay))

    def _calculate_retry_delay(self) -> float:
        """Calculate retry delay with random jitter.

        Returns:
            Delay in seconds with jitter applied
        """
        # Add random jitter: RETRY_TIMEOUT ± (RETRY_JITTER / 2)
        jitter = random.uniform(-self.RETRY_JITTER / 2, self.RETRY_JITTER / 2)
        return self.RETRY_TIMEOUT + jitter

    async def _execute_retry(self, delay: float) -> None:
        """Execute retry after delay.

        Args:
            delay: Seconds to wait before retrying
        """
        try:
            await asyncio.sleep(delay)

            if self._pending_command is None:
                return

            # HeishaMon only publishes changes: a command that sets the value the heat pump already
            # has is never answered. Checked here and not when sending, so a command that replaces
            # another one still sees what the first one changed in the meantime.
            if self._already_reported(self._pending_command.expected_value, self._pending_command.tolerance):
                _LOGGER.debug(
                    f"{self.name}: No new state, but {self._pending_command.expected_value} is already reported"
                )
                self._cancel_pending_command()
                self._clear_command_failure()
                self.async_write_ha_state()
                return

            # Check if we've exceeded max retries
            if self._pending_command.retry_count >= self.MAX_RETRIES:
                received_values = self._pending_command.received_values
                if received_values:
                    _LOGGER.warning(
                        f"{self.name}: Command failed after {self.MAX_RETRIES} retries "
                        f"(expected: {self._pending_command.expected_value}, "
                        f"received {len(received_values)} messages with values: {received_values})"
                    )
                else:
                    _LOGGER.warning(
                        f"{self.name}: Command failed after {self.MAX_RETRIES} retries "
                        f"(expected: {self._pending_command.expected_value}, no state updates received)"
                    )
                self._failed_commands += 1
                expected_value = self._pending_command.expected_value
                self._cancel_pending_command()
                self._report_command_failure(expected_value, received_values)
                return

            # Execute retry
            self._pending_command.retry_count += 1
            self._total_retries += 1
            self._last_retry_time = datetime.now()

            _LOGGER.info(
                f"{self.name}: Retrying command (attempt {self._pending_command.retry_count}/{self.MAX_RETRIES}, "
                f"expected value: {self._pending_command.expected_value})"
            )

            # Call the retry callback
            await self._pending_command.retry_callback()

            # Schedule next retry
            await self._schedule_retry()

        except asyncio.CancelledError:
            # Task was cancelled, this is expected
            pass
        except Exception as e:
            _LOGGER.error(
                f"{self.name}: Error during retry execution: {e}",
                exc_info=True
            )

    @property
    def _command_issue_id(self) -> Optional[str]:
        entity_id = getattr(self, "entity_id", None)
        return None if entity_id is None else f"command_failed_{entity_id}"

    def _report_command_failure(self, expected_value: Any, received_values: list[Any]) -> None:
        """Tell the user and automations that a command was not taken over."""
        hass = getattr(self, "hass", None)
        issue_id = self._command_issue_id
        if hass is None or issue_id is None:
            return
        received = self._last_reported.get(_value_kind(expected_value))
        if received is None:
            received = received_values[-1] if received_values else None
        received = "-" if received is None else str(received)
        hass.bus.async_fire(
            EVENT_COMMAND_FAILED,
            {
                "entity_id": self.entity_id,
                "expected": str(expected_value),
                "received": received,
                "attempts": self.MAX_RETRIES + 1,
            },
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="command_failed",
            translation_placeholders={
                "entity": self.entity_id,
                "expected": str(expected_value),
                "received": received,
                "attempts": str(self.MAX_RETRIES + 1),
            },
        )

    def _clear_command_failure(self) -> None:
        """Remove the report once a command of this entity was taken over."""
        hass = getattr(self, "hass", None)
        issue_id = self._command_issue_id
        if hass is not None and issue_id is not None:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    def _cancel_pending_command(self) -> None:
        """Cancel pending command and associated retry task."""
        self._pending_command = None

        if self._retry_task is not None:
            self._retry_task.cancel()
            self._retry_task = None

    async def async_will_remove_from_hass(self) -> None:
        """Clean up when entity is removed."""
        self._cancel_pending_command()
        self._clear_command_failure()
        await super().async_will_remove_from_hass()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return diagnostic attributes for monitoring retry behavior."""
        # Get base attributes from parent class if they exist
        base_attrs = {}
        if hasattr(super(), 'extra_state_attributes'):
            parent_attrs = super().extra_state_attributes
            if parent_attrs is not None:
                base_attrs = parent_attrs

        retry_attrs = {
            "retry_total_retries": self._total_retries,
            "retry_failed_commands": self._failed_commands,
            "retry_pending_command": self._pending_command is not None,
        }

        if self._last_retry_time is not None:
            retry_attrs["retry_last_retry_time"] = self._last_retry_time.isoformat()

        if self._pending_command is not None:
            retry_attrs["retry_pending_value"] = str(self._pending_command.expected_value)
            retry_attrs["retry_pending_attempts"] = self._pending_command.retry_count

        return {**base_attrs, **retry_attrs}
