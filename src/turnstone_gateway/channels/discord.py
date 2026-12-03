"""Discord channel (the SECOND bot, never the token of Turnstone's built-in gateway).

Outbound connection only (Discord gateway websocket); no inbound port.
Config entry `channels.discord`: `token_env`, `room_id` (old name `channel_id` still read),
`allowed_user_ids`, `mention_on`.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import replace
from typing import Any, Optional

from ..addr import address
from ..config import ConfigError, Entry, read_secret
from ..events import Event
from . import register
from .discord_render import Rendered, is_allowed, parse_button_id, render

log = logging.getLogger(__name__)
MESSAGE_MAX = 1900
DM = "dm"                 # marks a delivery ref as private messages: `dm:<user>:<message>,...`


def _split(text: str, limit: int = MESSAGE_MAX) -> list[str]:
    """Discord refuses a message over 2000 characters, so send several, split at line breaks."""
    out: list[str] = []
    for line in (text or "").splitlines(keepends=True):
        while len(line) > limit:                       # a single very long line
            out.append(line[:limit])
            line = line[limit:]
        if out and len(out[-1]) + len(line) <= limit:
            out[-1] += line
        elif line:
            out.append(line)
    return [part.strip("\n") for part in out if part.strip()]


_STYLES = {"positive": "success", "danger": "danger", "default": "secondary"}


class DiscordChannel:
    name = "discord"

    def __init__(self, entry: Entry) -> None:
        self.settings = entry.settings
        self.addr = address(self.name)              # `build` overwrites it with this bot's address
        # `room_id` is the name we use (a Discord "channel" is a room). The old
        # `channel_id` is still read so an existing config keeps working; config.py logs the warning.
        self.room_id = str(entry.settings.get("room_id")
                           or entry.settings.get("channel_id") or "").strip()
        self.token_env = str(entry.settings.get("token_env") or "DISCORD_TOKEN")
        self.retries = int(entry.settings.get("retries", 3))
        self.connected = False
        self._client: Any = None
        self._task: Optional[asyncio.Task] = None
        self._core: Any = None
        self._discord: Any = None

    # lifecycle ------------------------------------------------------------------
    async def start(self, core: Any) -> None:
        if not self.room_id.isdigit():
            raise ConfigError("channels.discord.room_id must be the numeric id of a Discord room "
                              "(the old name channel_id is still accepted)")
        token = read_secret(self.token_env, str(self.settings.get("token_file") or ""), "Discord token")
        if not token:
            raise ConfigError(f"Discord is enabled but neither {self.token_env} nor its token_file has a value")
        logging.getLogger("discord").setLevel(logging.WARNING)
        logging.getLogger("discord.client").setLevel(logging.ERROR)   # hides the "voice not supported" notes
        import discord  # the library; imported here so the gateway runs without it when Discord is off

        self._discord, self._core = discord, core
        client = discord.Client(
            intents=discord.Intents.default(),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        ready = asyncio.Event()

        from ..discord_commands import build_tree
        tree = build_tree(client, self._run_command, core)

        @client.event
        async def on_ready() -> None:
            self.connected = True
            log.info("discord connected", extra={"bot": str(client.user)})
            if not ready.is_set():
                await self._sync_commands(tree)
            ready.set()

        @client.event
        async def on_disconnect() -> None:
            self.connected = False

        @client.event
        async def on_resumed() -> None:
            self.connected = True

        @client.event
        async def on_interaction(interaction: Any) -> None:
            await self._on_interaction(interaction)

        self._client = client
        self._task = asyncio.create_task(client.start(token), name="discord-client")
        waiter = asyncio.create_task(ready.wait())
        done, _ = await asyncio.wait({self._task, waiter}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
        if self._task in done:                              # start() ended: login failed
            waiter.cancel()
            exc = self._task.exception()
            reason = "invalid bot token" if isinstance(exc, discord.LoginFailure) else f"{type(exc).__name__}: {exc}"
            raise ConfigError(f"Discord login failed: {reason}")
        if waiter not in done:
            waiter.cancel()
            await self.stop()
            raise ConfigError("Discord did not become ready within 30 seconds")

    async def stop(self) -> None:
        self.connected = False
        if self._client is not None:
            try:
                await self._client.close()
            except Exception:
                log.exception("discord close failed")
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
        self._client = self._task = None

    # outbound -------------------------------------------------------------------
    def _embed(self, r: Rendered) -> Any:
        return self._discord.Embed(title=r.title, description=r.text, colour=r.colour)

    def _view(self, r: Rendered) -> Any:
        if not r.buttons:
            return None
        ui, styles = self._discord.ui, self._discord.ButtonStyle
        view = ui.View(timeout=None)
        for b in r.buttons:
            view.add_item(ui.Button(label=b.label, custom_id=b.custom_id,
                                    style=getattr(styles, _STYLES.get(b.style, "secondary"))))
        return view

    async def _channel(self) -> Any:
        cid = int(self.room_id)
        return self._client.get_channel(cid) or await self._client.fetch_channel(cid)

    async def _retry(self, what: str, call: Any) -> Any:
        delay = 2.0
        for attempt in range(1, self.retries + 1):
            try:
                return await call()
            except (self._discord.HTTPException, OSError, asyncio.TimeoutError) as exc:
                status = getattr(exc, "status", None)
                if attempt == self.retries or (status is not None and 400 <= status < 500 and status != 429):
                    raise
                log.warning("discord %s failed, retrying", what,
                            extra={"attempt": attempt, "error": f"{type(exc).__name__}: {exc}"[:120]})
                await asyncio.sleep(delay)
                delay *= 2.5

    def _payload(self, r: Any) -> dict:
        kwargs: dict[str, Any] = {"embed": self._embed(r)}
        if r.mention:
            kwargs["content"] = r.mention
        view = self._view(r)
        if view is not None:
            kwargs["view"] = view
        return kwargs

    async def _dm(self, user_id: str, r: Any) -> str:
        """One private message. The id is `dm:<user>:<message>` so `update` knows where to look for it."""
        user = self._client.get_user(int(user_id)) or await self._client.fetch_user(int(user_id))
        message = await user.send(**self._payload(r))
        return f"{DM}:{user_id}:{message.id}"

    async def send(self, event: Event) -> str:
        r = render(event, self.settings)
        direct = self._core.direct_to(self.addr, event) if self._core is not None else []
        if direct:
            refs = []
            for user_id in direct:
                try:
                    refs.append(await self._retry("dm", lambda u=user_id: self._dm(u, r)))
                except Exception as exc:
                    # 50007 is "cannot send messages to this user": no shared server, or DMs are closed.
                    hint = " (the admin must share a server with the bot and allow its direct messages)" \
                        if getattr(exc, "code", None) == 50007 else ""
                    log.warning("discord direct message failed%s", hint,
                                extra={"user_id": user_id, "error": f"{type(exc).__name__}: {exc}"[:120]})
            if refs:
                return ",".join(refs)
            log.warning("discord direct delivery reached no admin, sending to the room instead",
                        extra={"addr": self.addr, "admins": len(direct)})
            r = replace(r, text=r.text + "\n\nThis was meant for the admins only, but none of them "
                                         "could be reached privately, so it went to the room.")

        async def call() -> Any:
            channel = await self._channel()
            return await channel.send(**self._payload(r))

        message = await self._retry("send", call)
        return str(message.id)

    async def update(self, ref: str, event: Event) -> None:
        r = render(event, self.settings)
        if ref.startswith(DM + ":"):
            for part in ref.split(","):
                _, _, rest = part.partition(":")
                user_id, _, message_id = rest.partition(":")
                try:
                    await self._retry("dm edit", lambda u=user_id, m=message_id: self._dm_edit(u, m, r))
                except Exception as exc:
                    log.warning("discord direct edit failed",
                                extra={"user_id": user_id, "error": f"{type(exc).__name__}: {exc}"[:120]})
            return

        async def call() -> Any:
            channel = await self._channel()
            return await channel.get_partial_message(int(ref)).edit(content=None, embed=self._embed(r), view=None)

        await self._retry("edit", call)

    async def _dm_edit(self, user_id: str, message_id: str, r: Any) -> None:
        user = self._client.get_user(int(user_id)) or await self._client.fetch_user(int(user_id))
        channel = user.dm_channel or await user.create_dm()
        await channel.get_partial_message(int(message_id)).edit(content=None, embed=self._embed(r), view=None)

    # inbound: slash commands ----------------------------------------------------
    async def _sync_commands(self, tree: Any) -> None:
        """Register the slash commands in the server of the configured channel (instant, unlike global ones)."""
        try:
            channel = await self._channel()
            guild = channel.guild
            tree.copy_global_to(guild=guild)
            synced = await tree.sync(guild=guild)
            log.info("discord slash commands registered", extra={"commands": [c.name for c in synced]})
        except self._discord.Forbidden:
            log.error("discord slash commands could NOT be registered: invite the bot again with the "
                      "`applications.commands` scope (messages and buttons still work)")
        except Exception as exc:
            log.error("discord slash commands could not be registered", extra={"error": f"{type(exc).__name__}: {exc}"[:160]})

    def _may_use(self, user_id: Any) -> bool:
        """The allowlist, Turnstone's channel links, or either - see identity.py.

        v1 answered this from `allowed_user_ids` alone. The directory now knows which
        Turnstone user a Discord id belongs to, which is the same question asked of the
        system that actually owns the answer.
        """
        on_allowlist = is_allowed(user_id, self.settings)
        if self._core is None:
            return on_allowlist
        return self._core.may_talk(self.addr, str(user_id), on_allowlist,
                                   str(self.settings.get("identity_source") or "both"))

    async def _run_command(self, interaction: Any, name: str, args: dict) -> None:
        user = interaction.user
        if not self._may_use(user.id):
            log.warning("unauthorized discord user sent a command", extra={"user_id": str(user.id), "command": name})
            await interaction.response.send_message("You are not allowed to use this.", ephemeral=True)
            self._core.emit(Event(type="unauthorized_user", severity="warning", source="discord",
                                  title="Unauthorized command",
                                  text=f"Discord user {user} (id {user.id}) sent '/{name}'. It was ignored."))
            return
        await interaction.response.defer(thinking=True)
        try:
            reply = await self._core.handle_command(self.addr, str(user.id), name, args)
        except Exception:
            log.exception("command failed")
            reply = "The command failed. Nothing else was changed."
        for part in _split(reply) or ["(no output)"]:
            await interaction.followup.send(part)

    # inbound: button taps -------------------------------------------------------
    async def _on_interaction(self, interaction: Any) -> None:
        parsed = parse_button_id((interaction.data or {}).get("custom_id", ""))
        if parsed is None:
            return
        action, key = parsed
        user = interaction.user
        if not self._may_use(user.id):
            log.warning("unauthorized discord user pressed a button", extra={"user_id": str(user.id), "action": action})
            await interaction.response.send_message("You are not allowed to use this.", ephemeral=True)
            self._core.emit(Event(type="unauthorized_user", severity="warning", source="discord",
                                  title="Unauthorized button press",
                                  text=f"Discord user {user} (id {user.id}) pressed '{action}'. It was ignored."))
            return
        try:
            reply = await self._core.handle_action(self.addr, str(user.id), action, key)
        except Exception:
            log.exception("handling a button press failed")
            reply = "Something went wrong. Nothing was changed. Use the browser."
        await interaction.response.send_message(reply, ephemeral=True)


register("discord", DiscordChannel)
