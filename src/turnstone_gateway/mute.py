"""Muting notifications, for a meeting or a quiet evening.

**The channel you type in is the boundary**. You cannot silence Telegram from
Discord; you open Telegram and mute there. So a mute is always a pair: (channel, target).

    /mute                      everything, on this bot
    /mute 30                   everything, on this bot, for 30 minutes
    /mute <session>            that session, on this bot
    /mute <session> 30         that session, on this bot, for 30 minutes
    /unmute [...]              the same, in reverse

Why per channel and not global: the global version is the dangerous one. If `/mute` in Discord
silences only Discord, Telegram keeps talking and you know you are still covered. When it silences
everything you are in total silence with nothing to remind you -- exactly what happened on
2026-11-16: a mute with no end time ran two and a half hours across three failed sessions.

A mute only silences NOTIFICATIONS. Replies to commands always come through, and nothing about
Turnstone changes: agents keep running and approvals keep waiting exactly as before.

Safeguard: a mute hides approval requests too, so an agent can sit blocked without the person
noticing. Therefore, when a mute ends (by time or by /unmute), the gateway reports what it held back
and announces every approval that is STILL waiting -- into that bot only. Nothing is lost, only
delayed.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

from .addr import channel_of, label
from .events import Event
from .state import State

log = logging.getLogger(__name__)

ALL = "all"
PREFIX = "mute:"
HELD_PREFIX = "mute.held:"


def scope(addr: str, target: str) -> str:
    """The stored name of one mute: one bot's address, then what is muted on it.

    `addr` is a bot address ("telegram/default"), so a mute belongs to one bot, not to a whole
    platform. The address never holds a colon, which is why this split is safe.
    """
    return f"{addr}:{target}"


def split(key: str) -> tuple[str, str]:
    channel, _, target = key.partition(":")
    return channel, target


def human_minutes(seconds: float) -> str:
    minutes = max(1, int(round(seconds / 60)))
    if minutes < 60:
        return f"{minutes} minute" + ("s" if minutes != 1 else "")
    hours, rest = divmod(minutes, 60)
    return f"{hours}h{rest:02d}m"


class Mute:
    def __init__(self, state: State, core: Any) -> None:
        self.state, self.core = state, core

    # storage --------------------------------------------------------------------
    def entries(self) -> dict[str, dict]:
        """scope -> {"until": float|None, "since": float, "name": str}, e.g. "discord:all"."""
        out: dict[str, dict] = {}
        for key, raw in self.state.kv_prefix(PREFIX).items():
            name = key[len(PREFIX):]
            if ":" not in name:          # written before mutes had channels; drop_legacy() removes it
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if isinstance(entry, dict):
                out[name] = entry
        return out

    def drop_legacy(self) -> int:
        """Delete mutes written before mutes became per-channel, and say so in the log.

        An old key names no channel, so the new code can neither describe it nor undo it. Deleting
        it means the worst case after an upgrade is one unexpected notification. Keeping it would
        mean unexplained silence, which is the failure this whole change exists to prevent.
        """
        gone = 0
        for prefix in (PREFIX, HELD_PREFIX):
            for key in list(self.state.kv_prefix(prefix)):
                if ":" not in key[len(prefix):]:
                    self.state.kv_delete(key)
                    gone += prefix == PREFIX
        if gone:
            log.warning("dropped mutes from before per-channel muting: nothing is muted now",
                        extra={"count": gone})
        return gone

    def _held(self, key: str) -> dict[str, int]:
        try:
            value = json.loads(self.state.kv_get(HELD_PREFIX + key, "{}") or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    # queries --------------------------------------------------------------------
    def hides(self, event: Event, addr: str) -> Optional[str]:
        """The scope whose mute hides this event on this bot, or None.

        `mute_ended` is never hidden: it is the message that explains the silence.
        """
        if event.type == "mute_ended":
            return None
        entries = self.entries()
        everything = scope(addr, ALL)
        if everything in entries:
            return everything
        ws_id = str(event.data.get("ws_id") or event.source or "")
        one = scope(addr, ws_id)
        return one if ws_id and one in entries else None

    def note_suppressed(self, key: str, event: Event) -> None:
        held = self._held(key)
        held[event.type] = held.get(event.type, 0) + 1
        self.state.kv_set(HELD_PREFIX + key, json.dumps(held))

    def _talking(self, addr: str) -> list[str]:
        """Bots other than this one that still reach a person. The console is a log, not a person."""
        return sorted(label(n) for n in getattr(self.core, "channels", {}) or {}
                      if n != addr and channel_of(n) != "console")

    def describe(self) -> list[str]:
        now = time.time()
        lines = []
        for key, entry in sorted(self.entries().items()):
            addr, target = split(key)
            what = "everything" if target == ALL else f"\"{entry.get('name') or target[:8]}\""
            until = entry.get("until")
            lines.append(f"{label(addr)}: {what}, " + ("no end time" if until is None else
                                                   f"another {human_minutes(max(0.0, until - now))}"))
        return lines

    # changing it ----------------------------------------------------------------
    def start(self, addr: str, target: str, name: str, minutes: Optional[float], actor: str) -> str:
        if minutes is not None and minutes <= 0:
            return "Give a number of minutes above zero, or no number at all for no end time."
        key = scope(addr, target)
        until = time.time() + minutes * 60 if minutes is not None else None
        self.state.kv_set(PREFIX + key, json.dumps({"until": until, "since": time.time(), "name": name}))
        self.state.audit(actor, "mute", key, f"name={name} minutes={minutes}")
        log.info("muted", extra={"bot": addr, "target": target, "minutes": minutes, "actor": actor})
        what = "Everything here" if target == ALL else f"\"{name}\" here"
        how_long = "with no end time" if minutes is None else f"for {human_minutes(minutes * 60)}"
        # Always say what is still talking. "Everything is muted" was true and useless: on
        # 2026-11-16 it was read as "this channel", and Telegram went quiet unnoticed.
        others = self._talking(addr)
        elsewhere = (f" {' and '.join(others)} still notifies you; mute there separately."
                     if others else "")
        here = "" if target == ALL else " Other sessions still notify you here."
        return (f"{what} is muted {how_long}, on {label(addr)} only.{elsewhere}{here} Nothing in Turnstone "
                f"changes: agents keep running and approvals keep waiting. When it ends you will be told what "
                f"you missed, and any approval still waiting will be shown again. /unmute ends it now.")

    async def stop(self, addr: str, target: str, actor: str, reason: str = "unmute") -> str:
        key = scope(addr, target)
        entries = self.entries()
        if key not in entries:
            return "Nothing is muted here." if target == ALL else "That session is not muted here."
        entry = entries.pop(key)
        self.state.kv_delete(PREFIX + key)
        self.state.audit(actor, "unmute", key, f"reason={reason}")
        log.info("unmuted", extra={"bot": addr, "target": target, "reason": reason, "actor": actor})
        held = self._held(key)
        self.state.kv_delete(HELD_PREFIX + key)
        # The whole channel may still be muted: keep the counts there rather than reporting now.
        covering = scope(addr, ALL) if (target != ALL and scope(addr, ALL) in entries) else ""
        if covering:
            merged = self._held(covering)
            for kind, count in held.items():
                merged[kind] = merged.get(kind, 0) + count
            self.state.kv_set(HELD_PREFIX + covering, json.dumps(merged))
            return (f"Unmuted, but everything on {label(addr)} is still muted. "
                    "Use /unmute to end that too.")
        await self._report(addr, target, entry, held, reason)
        return ("Unmuted." if target != ALL
                else f"Unmuted. Notifications are flowing again on {label(addr)}.")

    async def check_expired(self) -> None:
        now = time.time()
        for key, entry in self.entries().items():
            until = entry.get("until")
            if until is not None and until <= now:
                addr, target = split(key)
                await self.stop(addr, target, "gateway", reason="time")

    async def _report(self, addr: str, target: str, entry: dict, held: dict[str, int], reason: str) -> None:
        """Tell this bot, and only this bot, what its silence cost."""
        name = "Everything" if target == ALL else f"\"{entry.get('name') or target[:8]}\""
        lasted = human_minutes(max(0.0, time.time() - float(entry.get("since") or time.time())))
        how = "the time ran out" if reason == "time" else "you unmuted"
        total = sum(held.values())
        if total:
            kinds = ", ".join(f"{count} {kind.replace('_', ' ')}" for kind, count in sorted(held.items()))
            body = f"{total} notification" + ("s were" if total != 1 else " was") + f" held back: {kinds}."
        else:
            body = "Nothing was held back."
        waiting = 0
        if self.core.on_unmute is not None:
            try:
                waiting = await self.core.on_unmute(None if target == ALL else target, addr)
            except Exception:
                log.exception("could not re-announce the approvals after a mute")
        if waiting:
            body += (f" {waiting} approval" + ("s are" if waiting != 1 else " is") +
                     " still waiting and " + ("they are" if waiting != 1 else "it is") + " shown again now.")
        self.core.emit(Event(type="mute_ended", title=f"Mute ended: {name}", source="gateway",
                             only_bot=addr,
                             text=f"{name} was muted on {label(addr)} for {lasted}, until {how}. {body}",
                             data={"bot": addr, "target": target, "held": held,
                                   "waiting": waiting, "reason": reason}))
