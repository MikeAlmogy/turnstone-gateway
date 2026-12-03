"""The normalized event that travels from producers (Turnstone client, watchdog) to channels.

`type` is the notification type and equals a key under `notifications:` in the config (List A).
`key` identifies the logical message: publishing the same (type, key) again edits the message
that was already sent instead of sending a new one.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

SEVERITIES = ("info", "warning", "critical")


@dataclass(frozen=True)
class Action:
    """A button under a message, e.g. Approve / Deny / Always approve."""

    id: str
    label: str
    style: str = "default"      # default | positive | danger
    confirm: str = ""           # non-empty: the channel must ask for one confirmation tap with this text


@dataclass(frozen=True)
class Event:
    type: str
    text: str
    title: str = ""
    severity: str = "info"
    source: str = ""            # where it came from: a session id, a check name, "gateway"
    key: str = ""
    actions: tuple[Action, ...] = ()
    data: Mapping[str, Any] = field(default_factory=dict)
    only_bot: str = ""          # non-empty: one bot's address. Used when a bot comes back from a mute.
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if not self.type:
            raise ValueError("Event.type is required")
        if self.severity not in SEVERITIES:
            raise ValueError(f"Event.severity must be one of {SEVERITIES}, got {self.severity!r}")

    def with_text(self, text: str) -> "Event":
        return replace(self, text=text)
