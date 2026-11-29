"""Command bundle of the firmware: build a request, read its result.

HeishaMon (fork) takes several commands in one message on
``<base>/commands/bundle`` and answers on ``<base>/commands/result``:

- request: ``{"id": "<id>", "commands": {"SetQuietMode": "1", ...}}``
- result: ``{"id": "<id>", "accepted": [...], "rejected": [{"name": ..., "reason": ...}]}``,
  or with ``error`` when the bundle was refused as a whole (then ``id`` may be null).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

MAX_COMMANDS = 10
MAX_BYTES = 768
MAX_PAYLOAD = 255
# 1 to 32 printable ASCII characters without " and \
ID_PATTERN = re.compile(r'[\x20-\x21\x23-\x5b\x5d-\x7e]{1,32}')


class BundleError(Exception):
    """The bundle could not be sent or was refused as a whole."""


@dataclass(frozen=True)
class Rejected:
    name: str
    reason: str


@dataclass(frozen=True)
class BundleResult:
    """The answer of HeishaMon to one bundle."""

    id: Optional[str]
    accepted: tuple[str, ...] = ()
    rejected: tuple[Rejected, ...] = ()
    # set when the bundle was refused as a whole
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        """True when every command was accepted."""
        return self.error is None and not self.rejected


def build_request(bundle_id: str, commands: dict[str, Any]) -> str:
    """Return the JSON text of a bundle; raise BundleError when the firmware would refuse it."""
    if not isinstance(bundle_id, str) or not ID_PATTERN.fullmatch(bundle_id):
        raise BundleError("invalid_id")
    if not commands:
        raise BundleError("no_commands")
    if len(commands) > MAX_COMMANDS:
        raise BundleError("too_many_commands")
    payloads: dict[str, str] = {}
    for name, value in commands.items():
        if value is None:
            raise BundleError("invalid_value")
        text = value if isinstance(value, str) else _text(value)
        if len(text) > MAX_PAYLOAD:
            raise BundleError("invalid_value")
        payloads[str(name)] = text
    message = json.dumps({"id": bundle_id, "commands": payloads}, separators=(",", ":"))
    if len(message.encode("utf-8")) > MAX_BYTES:
        raise BundleError("oversize")
    return message


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def parse_result(payload: Any) -> Optional[BundleResult]:
    """Read a result message; None when it is not one."""
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or "id" not in data:
        return None
    bundle_id = data.get("id")
    if bundle_id is not None and not isinstance(bundle_id, str):
        return None
    accepted = data.get("accepted") or []
    rejected = data.get("rejected") or []
    if not isinstance(accepted, list) or not isinstance(rejected, list):
        return None
    error = data.get("error")
    return BundleResult(
        id=bundle_id,
        accepted=tuple(str(name) for name in accepted),
        rejected=tuple(
            Rejected(str(item.get("name", "")), str(item.get("reason", "")))
            for item in rejected
            if isinstance(item, dict)
        ),
        error=None if error is None else str(error),
    )
