"""Built-in `console` channel: writes every event to the log. For testing and for a first deploy."""
from __future__ import annotations

import logging
from typing import Any

from ..addr import address
from ..config import Entry
from ..events import Event
from . import register

log = logging.getLogger(__name__)


class ConsoleChannel:
    name = "console"

    def __init__(self, entry: Entry) -> None:
        self.settings = entry.settings
        self.addr = address(self.name)              # `build` overwrites it with this bot's address
        self.sent: list[Event] = []                 # kept for tests and debugging
        self.updated: list[tuple[str, Event]] = []
        self._keep = int(entry.settings.get("keep", 200))

    async def start(self, core: Any) -> None:
        log.info("console channel started")

    async def stop(self) -> None:
        log.info("console channel stopped")

    def _log(self, what: str, event: Event) -> None:
        log.info(
            "%s: [%s] %s",
            what,
            event.type,
            event.title or event.text[:80],
            extra={
                "event_id": event.id,
                "event_type": event.type,
                "severity": event.severity,
                "source": event.source,
                "key": event.key,
                "text": event.text,
                "actions": [a.id for a in event.actions],
            },
        )

    async def send(self, event: Event) -> str:
        self.sent.append(event)
        del self.sent[: -self._keep]
        self._log("event", event)
        return event.id

    async def update(self, ref: str, event: Event) -> None:
        self.updated.append((ref, event))
        del self.updated[: -self._keep]
        self._log("update", event)


register("console", ConsoleChannel)
