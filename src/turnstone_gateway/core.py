"""The core: an in-process bus plus the router that takes events to channels.

Rules the router enforces:
- an event type that is missing or disabled under `notifications:` goes nowhere;
- a notification entry may name `channels: [...]`; otherwise every enabled channel gets it;
- the same (type, key) published again EDITS the earlier message instead of sending a new one;
- one failing channel never blocks the others;
- every delivery ref is stored, so messages can still be edited after a restart.

The core never makes a decision about an approval. It only moves messages (plan, hard constraint).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Mapping, Optional

from . import delivery, notifications
from .addr import channel_of
from .channels import Channel
from .config import Config, ConfigError
from .events import Event
from .state import State

log = logging.getLogger(__name__)


class Core:
    def __init__(self, cfg: Config, state: State, channels: Mapping[str, Channel]) -> None:
        self.cfg, self.state, self.channels = cfg, state, dict(channels)
        self._queue: asyncio.Queue[Optional[Event]] = asyncio.Queue()
        self._worker: Optional[asyncio.Task] = None
        self.commands = None          # set by __main__ when Turnstone is reachable (commands.Commands)
        self.approvals = None         # set by __main__ when Turnstone is reachable (approvals.ApprovalHandler)
        self.mute = None              # set by __main__ (mute.Mute)
        self.people = None            # set by __main__ (people.People): the roles of each bot
        self.identity = None          # set by __main__ (identity.Identity)
        self.phraser = None           # set by __main__ (phraser.Phraser); None or off = send as it is
        self.on_unmute = None         # set by __main__: re-announce approvals when a mute ends
        self._mute_watch: Optional[asyncio.Task] = None
        self.failed: dict[str, str] = {}   # bot address -> why it did not start, for /health
        notifications.discover()

    # lifecycle ------------------------------------------------------------------
    def _needs_an_admin(self, addr: str) -> None:
        """Every bot must have an admin, or it does not start.

        A bot nobody can approve on is worse than no bot: an agent asks, the card is delivered,
        and there is no one who may answer it. Nor could it be fixed from chat, because changing
        the list is itself an admin action. So it is refused out loud at startup instead.

        The check is on the EFFECTIVE admins, not on the config alone: an admin added from chat
        counts, or adding one and restarting would kill the bot.
        """
        if channel_of(addr) == "console":
            return                        # a log, not a chat: nobody talks to it
        if self.people is None:
            return                        # roles are not wired up at all (some tests)
        if not self.people.admins(addr):
            raise ConfigError(
                f"bot `{addr}` has no admin, so nobody could approve anything on it. Give it "
                f"`bot_admin_id` in the config under channels.{channel_of(addr)}, or take the bot out.")

    async def start(self) -> None:
        self.failed = {}
        for name, channel in list(self.channels.items()):
            try:
                self._needs_an_admin(name)
                await channel.start(self)
            except ConfigError as exc:
                self.failed[name] = str(exc)
                log.error("bot did not start; it is switched off", extra={"bot": name, "reason": str(exc)})
                del self.channels[name]
            except Exception as exc:
                self.failed[name] = f"{type(exc).__name__}: {exc}"[:200]
                log.exception("bot failed to start; it is switched off", extra={"bot": name})
                del self.channels[name]
        self._worker = asyncio.create_task(self._run(), name="core-bus")
        if self.mute is not None:
            self._mute_watch = asyncio.create_task(self._watch_mutes(), name="mute-watch")

    async def stop(self) -> None:
        if self._mute_watch is not None:
            self._mute_watch.cancel()
            await asyncio.gather(self._mute_watch, return_exceptions=True)
            self._mute_watch = None
        if self._worker is not None:
            await self._queue.put(None)
            await self._worker
            self._worker = None
        for name, channel in self.channels.items():
            try:
                await channel.stop()
            except Exception:
                log.exception("channel failed to stop", extra={"channel": name})

    async def _watch_mutes(self) -> None:
        while True:
            try:
                await self.mute.check_expired()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("the mute watcher failed")
            await asyncio.sleep(15)

    # bus ------------------------------------------------------------------------
    def emit(self, event: Event) -> None:
        """Queue an event. Producers never wait for channels."""
        self._queue.put_nowait(event)

    async def drain(self) -> None:
        """Wait until everything queued so far has been routed."""
        await self._queue.join()

    async def _run(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                if event is None:
                    return
                await self.publish(event)
            except Exception:
                log.exception("routing failed", extra={"event_type": getattr(event, "type", None)})
            finally:
                self._queue.task_done()

    # router ---------------------------------------------------------------------
    def _targets(self, event_type: str) -> list[str]:
        entry = self.cfg.notifications.get(event_type)
        if entry is None or not entry.enabled:
            return []
        wanted = entry.settings.get("channels")
        names = list(self.channels)
        if isinstance(wanted, list):
            # An entry may name a whole channel ("telegram", meaning every bot on it) or one bot
            # ("telegram/adam"). `self.channels` is keyed by address, so match either way.
            picked = {str(w) for w in wanted}
            names = [n for n in names if n in picked or channel_of(n) in picked]
        return names

    async def publish(self, event: Event) -> dict[str, str]:
        """Route one event now. Returns channel -> delivery ref for what was sent or edited."""
        targets = self._targets(event.type)
        if event.only_bot:
            targets = [name for name in targets if name == event.only_bot]
        if not targets:
            return {}
        if self.mute is not None:
            # A mute belongs to one channel, so it removes that channel from the list instead of
            # dropping the event. Muting Discord must not silence Telegram.
            allowed = []
            for name in targets:
                hidden_by = self.mute.hides(event, name)
                if hidden_by is None:
                    allowed.append(name)
                    continue
                self.mute.note_suppressed(hidden_by, event)
                # Name the session, not just the type: coming back after a long mute, "3 job_failed"
                # cannot tell you WHICH session fell over, and the log should answer that on its own.
                log.info("held back while muted",
                         extra={"event_type": event.type, "muted": hidden_by, "channel": name,
                                "source": event.source, "title": event.title})
            targets = allowed
            if not targets:
                return {}
        # Once per event, not once per bot, and only after the mute check so that a held-back
        # event costs nothing. `condense` never raises and returns the event as it was on any problem.
        if self.phraser is not None and self.phraser.wants(event):
            event = await self.phraser.condense(event)
        prepared = notifications.prepare(event, self.cfg.notifications[event.type])
        if prepared is None:
            return {}
        existing = self.state.deliveries(prepared.type, prepared.key) if prepared.key else {}
        done: dict[str, str] = {}
        for name in targets:
            channel = self.channels[name]
            try:
                if name in existing:
                    await channel.update(existing[name], prepared)
                    done[name] = existing[name]
                else:
                    ref = await channel.send(prepared)
                    done[name] = ref
                    if prepared.key:
                        self.state.save_delivery(prepared.type, prepared.key, name, ref, prepared.id)
            except Exception:
                log.exception("delivery failed", extra={"channel": name, "event_type": prepared.type})
        return done

    def bot_settings(self, addr: str) -> dict:
        """The config settings of one bot, by address."""
        for at, _entry, bot in self.cfg.enabled_bots():
            if at == addr:
                return dict(bot.settings)
        return {}

    def direct_to(self, addr: str, event: Event) -> list[str]:
        """Ids to send this event to privately, or `[]` for the bot's normal audience.

        Only approval cards are ever sent privately, and only when that bot is set to `direct`.
        Notifications always go to the whole audience: they carry no buttons and nothing waits on
        them. A channel that gets a non-empty list must still fall back to the group if it cannot
        deliver, so that an approval is never lost (see delivery.py).
        """
        if event.type != "approval_required" or self.people is None:
            return []
        if delivery.mode(self.state, addr, self.bot_settings(addr)) != delivery.DIRECT:
            return []
        return sorted(self.people.admins(addr))

    def may_talk(self, addr: str, user_id: str, on_allowlist: bool, source: str = "both") -> bool:
        """May this person say anything to this bot at all? Deny by default.

        Three sources, and any one of them is enough: a role on this bot given from chat, the
        channel's own allowlist, or Turnstone's channel links. Note the identity question is asked
        about the PLATFORM, never the bot, because that is what Turnstone's links key on.
        """
        if self.people is not None and self.people.knows(addr, user_id):
            return True
        if self.identity is None:
            return on_allowlist
        return self.identity.may_use(channel_of(addr), user_id, on_allowlist, source)

    async def handle_action(self, addr: str, user_id: str, action: str, key: str) -> str:
        """A button was pressed on the bot at `addr`. Returns the text shown to that user.

        The decision itself is made in `approvals.ApprovalHandler`; the core only routes.
        """
        if self.approvals is None:
            self.state.audit(f"{addr}:{user_id}", f"button:{action}", key, "no connection to Turnstone")
            return "I have no connection to Turnstone right now. Nothing was changed. Use the browser."
        return await self.approvals.handle(addr, user_id, action, key)

    async def handle_command(self, addr: str, user_id: str, name: str, args: Mapping) -> str:
        """A command sent to the bot at `addr`. Returns the text to show."""
        if self.commands is None:
            return "Commands are not available right now: the gateway has no connection to Turnstone."
        return await self.commands.run(addr, user_id, name, args)

    async def update(self, original_type: str, key: str, event: Event) -> dict[str, str]:
        """Edit the message that was sent for (original_type, key), e.g. approval -> handled.

        `event.type` decides whether this is enabled (e.g. `approval_handled`); nothing new is sent.
        """
        if not self._targets(event.type):
            return {}
        prepared = notifications.prepare(event, self.cfg.notifications[event.type])
        if prepared is None:
            return {}
        done: dict[str, str] = {}
        for name, ref in self.state.deliveries(original_type, key).items():
            channel = self.channels.get(name)
            if channel is None:
                continue
            try:
                await channel.update(ref, prepared)
                done[name] = ref
            except Exception:
                log.exception("update failed", extra={"channel": name, "event_type": prepared.type})
        return done
