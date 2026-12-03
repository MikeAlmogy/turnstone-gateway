"""Condense long notifications through a PhraserAI service (v2.0).

**Off unless configured.** The service address comes from an environment variable (`PHRASER_URL`
by default, set in `.env`). Empty or missing means the whole feature does nothing and every
message goes out exactly as before.

**Which messages.** `phraser.types` in the config is a list of notification types with a yes or
no each. A type that is not listed is never condensed. The default, when the section is absent,
is `job_finished` only: it is the one that carries a whole answer. The list is read live, so
`/reload` changes it without a restart.

**Never lose a message.** Whatever goes wrong (service down, slow, bad answer, an answer that is
not shorter than the original) the message is sent as it was. The summary is an improvement, never
a requirement, and a failure is logged and shown by `/config`, not raised.

**A summary is not the original.** It is marked with a closing line (`marker`, default
"(summary)") so nobody mistakes it for the full text. Approval requests are not in the default
list on purpose: an approval card must show the real request, and a summary can hide exactly what
matters. Turning it on is allowed and warned about at startup.

The contract with the service is deliberately tiny, so any implementation will do:

    POST <PHRASER_URL>   {"text": "...", "max_lines": 4}   ->   {"summary": "..."}

with `Authorization: Bearer <PHRASER_TOKEN>` only when that variable is set. Neither the address
(beyond host and port) nor the token is ever logged or shown, and the message text is not logged.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

import httpx

from .config import Config, PhraserConfig
from .events import Event

# httpx logs every request line at INFO, address and path included. The address may hold a key.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

log = logging.getLogger(__name__)

_GAP = "\n[...]\n"


def _shrink(text: str, limit: int) -> str:
    """Text cut to about `limit` characters, keeping the start and, more of, the end.

    The end gets two thirds because a finished job usually ends with its conclusion and with what
    it is waiting for, and those are exactly what a reader needs.
    """
    if len(text) <= limit:
        return text
    room = max(limit - len(_GAP), 2)
    head = room // 3
    return text[:head] + _GAP + text[len(text) - (room - head):]


class Phraser:
    def __init__(self, cfg: Config, env: Optional[Mapping[str, str]] = None, transport: Any = None) -> None:
        self.cfg = cfg                       # replaced by /reload, so settings are always read live
        self._env = os.environ if env is None else env
        self._transport = transport          # tests only
        self.last_ok: Optional[bool] = None
        self.last_error = ""
        self.last_at = 0.0

    @property
    def settings(self) -> PhraserConfig:
        return self.cfg.phraser

    # configuration ----------------------------------------------------------------
    def _raw_url(self) -> str:
        return str(self._env.get(self.settings.url_env, "") or "").strip()

    def url(self) -> str:
        """The service address, or an empty string when the feature is off or the value is unusable."""
        value = self._raw_url()
        return value if value.startswith(("http://", "https://")) else ""

    def enabled(self) -> bool:
        return bool(self.url())

    def wants(self, event: Event) -> bool:
        """Should this event be condensed? Off, not listed, set to false, or short: no."""
        if not self.enabled() or not event.text:
            return False
        if self.settings.types.get(event.type) is not True:
            return False
        return len(event.text) >= self.settings.min_chars

    def status(self) -> str:
        """One line for `/config` and the log. Host and port only, never the full address."""
        name = self.settings.url_env
        raw = self._raw_url()
        if not raw:
            return f"off ({name} is empty)"
        if not self.url():
            return f"off ({name} is not an http:// or https:// address)"
        parts = urlsplit(self.url())
        on = sorted(t for t, v in self.settings.types.items() if v is True)
        line = f"on, {parts.hostname}{':' + str(parts.port) if parts.port else ''}, for " \
               + (", ".join(on) if on else "no type (the list is empty)")
        if self.last_ok is False:
            line += f"; last call failed ({self.last_error}), messages go out unsummarised"
        return line

    # the call ---------------------------------------------------------------------
    def _failed(self, why: str) -> None:
        self.last_ok, self.last_error, self.last_at = False, why, time.time()
        log.warning("phraser did not condense a message; it was sent as it was", extra={"why": why})

    async def condense(self, event: Event) -> Event:
        """The event with a shorter text, or the event unchanged. Never raises."""
        s = self.settings
        url = self.url()
        if not url:
            return event
        headers = {}
        token = str(self._env.get(s.token_env, "") or "").strip()
        if token:
            headers["Authorization"] = "Bearer " + token
        body = {"text": _shrink(event.text, s.max_input_chars), "max_lines": s.max_lines}
        try:
            async with httpx.AsyncClient(timeout=s.timeout_seconds, transport=self._transport) as client:
                response = await client.post(url, json=body, headers=headers)
            response.raise_for_status()
            summary = str(response.json().get("summary") or "").strip()
        except Exception as exc:                      # the network, a status, bad JSON: all the same to us
            self._failed(type(exc).__name__)
            return event
        if not summary:
            self._failed("empty summary")
            return event
        self.last_ok, self.last_error, self.last_at = True, "", time.time()
        if len(summary) >= len(event.text):
            return event                              # nothing gained, and the original is the truth
        marker = s.marker.strip()
        return event.with_text(summary + ("\n" + marker if marker else ""))
