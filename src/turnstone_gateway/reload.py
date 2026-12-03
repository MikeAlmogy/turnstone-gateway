"""Re-read the config file on command (v2.0 step 6, H.2 as the owner re-scoped it on 2026-11-17).

**By command, not automatic.** A file watcher was dropped: a half-saved file would be picked up
mid-write, and a config change is a decision, not an accident. So an admin says `/reload` and gets
an answer.

Validate, then swap. The new file is parsed first; if it does not parse, nothing at all changes and
the error comes back as text. There is no window in which the gateway runs on half a config.

Not everything can change while the gateway runs, and the honest thing is to say so rather than to
pretend. A live connection, an open database and a bound socket were all made once at startup:

    live now            notifications, watchdog checks, log level, and three per-bot keys
                        (`bot_admin_id`, `allowed_user_ids`, `approval_delivery`)
    needs a restart     the Turnstone url or token, the state file, the health port, adding or
                        removing a bot, and any other per-bot key (a token, a room id, an
                        allowlist variable -- all of them are read when the bot connects)

So `/reload` reports two lists: what took effect, and what is waiting for a restart. A setting in
the second list keeps working on its old value until then; it is never half-applied.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from .addr import label
from .config import Config, ConfigError, load_config
from .config import warnings as config_warnings
from .logsetup import setup_logging
from .watchdog import known_probes

log = logging.getLogger(__name__)

# The only per-bot keys that are read fresh on every use. Everything else in a bot's settings is
# read once, when that bot connects, so changing it needs the container restarted.
LIVE_BOT_KEYS = frozenset({"bot_admin_id", "allowed_user_ids", "approval_delivery"})


def _bots(cfg: Config) -> dict[str, dict]:
    return {at: dict(bot.settings) for at, _entry, bot in cfg.enabled_bots()}


def _section(cfg: Config, name: str) -> dict[str, tuple[bool, dict]]:
    return {e.name: (e.enabled, dict(e.settings)) for e in getattr(cfg, name).values()}


def _named(old: dict, new: dict, what: str) -> list[str]:
    """`what` was added, removed or changed. One line each, in the user's words."""
    out = []
    for key in sorted(set(new) - set(old)):
        out.append(f"{what} `{key}` was added")
    for key in sorted(set(old) - set(new)):
        out.append(f"{what} `{key}` was removed")
    for key in sorted(set(old) & set(new)):
        if old[key] != new[key]:
            out.append(f"{what} `{key}` changed")
    return out


def compare(old: Config, new: Config) -> tuple[list[str], list[str]]:
    """(what a swap puts into effect now, what is waiting for a restart)."""
    live, later = [], []

    if old.log_level != new.log_level:
        live.append(f"the log level is now {new.log_level}")
    live += _named(_section(old, "notifications"), _section(new, "notifications"), "notification")
    live += _named(_section(old, "checks"), _section(new, "checks"), "check")
    if old.phraser != new.phraser:
        live.append("the phraser settings (the address itself comes from the environment and is "
                    "read on every call)")

    if old.turnstone != new.turnstone:
        later.append("the Turnstone url or token settings changed; the event stream and every "
                     "client were opened with the old ones")
    if old.state_path != new.state_path:
        later.append(f"the state file is now {new.state_path}; the old one is still open")
    if old.health != new.health:
        later.append("the health server address or port changed; the socket is already bound")

    before, after = _bots(old), _bots(new)
    for at in sorted(set(after) - set(before)):
        later.append(f"bot `{at}` was added; it has no connection yet")
    for at in sorted(set(before) - set(after)):
        later.append(f"bot `{at}` was removed; it is still connected")
    for at in sorted(set(before) & set(after)):
        was, now = before[at], after[at]
        for key in sorted(set(was) | set(now)):
            if was.get(key) == now.get(key):
                continue
            if key in LIVE_BOT_KEYS:
                live.append(f"`{key}` of {label(at)}")
            else:
                later.append(f"`{key}` of {label(at)} changed; that one is read when the bot connects")
    return live, later


def describe(cfg: Config, core: Any = None) -> list[str]:
    """What the gateway is running on now, for `/config`. Never a secret: names only, no values."""
    out = [f"Turnstone: {cfg.turnstone.url}",
           f"Token comes from: {cfg.turnstone.token_env or cfg.turnstone.token_file or 'nowhere yet'}",
           f"Log level: {cfg.log_level}", "", "Bots:"]
    for at, _entry, bot in cfg.enabled_bots():
        live = core is not None and at in getattr(core, "channels", {})
        state = "running" if live else "NOT running"
        if not live and core is not None and at in getattr(core, "failed", {}):
            state = "did not start: " + str(core.failed[at])
        bits = []
        people = getattr(core, "people", None) if core is not None else None
        if people is not None:
            bits.append(f"{len(people.admins(at))} admin(s), {len(people.users(at))} user(s)")
        mode = str(bot.settings.get("approval_delivery") or "group")
        bits.append(f"approvals: {mode}")
        out.append(f"  {at} - {state} - {', '.join(bits)}")
    phraser = getattr(core, "phraser", None) if core is not None else None
    out += ["", "Phraser: " + (phraser.status() if phraser is not None else "not set up")]
    out += ["", "Notifications on: " + (", ".join(e.name for e in cfg.enabled("notifications")) or "none"),
            "Checks on: " + (", ".join(e.name for e in cfg.enabled("checks")) or "none")]
    off = [name for name, e in cfg.notifications.items() if not e.enabled]
    if off:
        out.append("Notifications off: " + ", ".join(sorted(off)))
    return out


class Reloader:
    """Holds what `/reload` has to touch. Built in `__main__`, which is the only place that knows
    the config path and owns the watchdog."""

    def __init__(self, path: str, core: Any, source: Any = None, watchdog: Any = None) -> None:
        self.path, self.core, self.source, self.watchdog = path, core, source, watchdog

    def _swap(self, new: Config) -> None:
        """Point everything that reads the config live at the new one. No awaits: either all of
        these happen or none of them do."""
        for holder in (self.core, self.core.people, self.core.commands, self.core.approvals,
                       self.core.phraser, self.source):
            if holder is not None:
                holder.cfg = new
        if self.source is not None:
            stream = new.checks.get("event_stream")
            self.source.silence = float(stream.settings.get("silence_seconds", 15)) if stream else 15.0

    async def run(self, by: str) -> str:
        """Load, validate, swap, report. Returns the text to show, whatever happened."""
        old = self.core.cfg
        try:
            new = load_config(self.path)
        except ConfigError as exc:
            log.warning("reload refused: the file does not parse", extra={"by": by})
            return f"Nothing changed. The config file has a problem:\n{exc}"

        live, later = compare(old, new)
        problems = config_warnings(new, frozenset(known_probes()))
        self._swap(new)
        if self.watchdog is not None:
            # The probes were started from the old list, so they are restarted from the new one.
            try:
                await self.watchdog.stop()
                self.watchdog.cfg = new
                await self.watchdog.start()
            except Exception as exc:
                log.exception("the watchdog did not come back after a reload")
                later.append(f"the watchdog did not restart ({type(exc).__name__}); "
                             "restart the container")
        if old.log_level != new.log_level:
            setup_logging(new.log_level)
        self.core.state.audit(by, "reload", self.path, f"{len(live)} applied, {len(later)} pending")
        log.info("config reloaded", extra={"by": by, "applied": len(live), "pending": len(later)})

        lines = ["Config re-read."]
        lines.append(("In effect now: " + "; ".join(live)) if live else
                     "Nothing that can change while running is different.")
        if later:
            lines.append("Needs the container restarted: " + "; ".join(later))
        if problems:
            lines.append("Worth a look: " + "; ".join(problems))
        return "\n".join(lines)
