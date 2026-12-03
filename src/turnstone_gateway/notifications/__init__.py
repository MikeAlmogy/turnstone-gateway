"""Notification types (List A): each is a config entry, optionally with a small module.

A type needs NO module to work: the generic step below clips the text to `max_chars`.
A type that wants its own formatting adds a module to this package that calls
`register("type_name", prepare)`; `prepare(event, settings)` returns the event to send, or
None to drop it. No core changes.
"""
from __future__ import annotations

import importlib
import pkgutil
from typing import Any, Callable, Mapping, Optional

from ..config import Entry
from ..events import Event

Prepare = Callable[[Event, Mapping[str, Any]], Optional[Event]]
_PREPARERS: dict[str, Prepare] = {}


def register(name: str, prepare: Prepare) -> None:
    _PREPARERS[name] = prepare


def discover() -> None:
    for module in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{module.name}")


_SENTENCE_END = (". ", "! ", "? ", ".\n", "!\n", "?\n")
_NOTE_ROOM = 32          # characters reserved for "[+1,234 more characters]"


def _cut(text: str, room: int) -> str:
    """`text` shortened to `room` characters, ending at a sentence if it can, else at a word."""
    head = text[:room]
    end = max((head.rfind(mark) + 1 for mark in _SENTENCE_END), default=0)
    if end > room // 2:
        return head[:end].rstrip()
    space = head.rfind(" ")
    return (head[:space] if space > room // 2 else head).rstrip()


def clip(text: str, limit: int) -> str:
    """Shorten `text` to at most `limit` characters, on a boundary, and say what was left out.

    A message that stops mid-word reads as broken rather than short, and a bare "..." cannot say
    whether one line is missing or three pages -- which is the one thing you need in order to
    decide whether to open the session. Found on 2026-11-16: a finished-session summary arrived
    ending "Retrying with a much shorter prompt to see wh...".

    Below roughly 64 characters there is no room to explain, so the old short form is kept.
    """
    if limit <= 0 or len(text) <= limit:
        return text
    if limit < _NOTE_ROOM * 2:
        return _cut(text, max(limit - 3, 1)) + "..."
    kept = _cut(text, limit - _NOTE_ROOM)
    return f"{kept} [+{len(text) - len(kept):,} more characters]"


def prepare(event: Event, entry: Entry) -> Optional[Event]:
    """Type-specific step (if a module registered one), then generic clipping."""
    custom = _PREPARERS.get(event.type)
    if custom is not None:
        result = custom(event, entry.settings)
        if result is None:
            return None
        event = result
    limit = entry.settings.get("max_chars")
    if isinstance(limit, int) and not isinstance(limit, bool):
        event = event.with_text(clip(event.text, limit))
    return event
