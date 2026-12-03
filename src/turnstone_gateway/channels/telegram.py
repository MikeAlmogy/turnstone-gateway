"""Telegram channel. Bot API over HTTPS with long polling: outbound connections only, no new dependency.

Who the bot receives from and sends to: ONLY the user ids in the allowlist (deny by default).
Receiving: every update whose sender is not listed is dropped before anything else looks at it.
Sending: every outgoing call passes `_api`, which refuses any chat that is not on the list. The ids come from
the environment variable named in `allowed_user_ids_env` (default `TELEGRAM_AUTH_USER_ID`, one id
or several separated by commas) plus the optional config list `allowed_user_ids`. Nothing is
hard-coded. Anyone else gets no answer at all; the attempt is logged and reported.

Messages go to the private chat of each allowed user (in Telegram a private chat id equals the
user id). The user must have opened the bot and pressed Start once, or Telegram refuses delivery.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from typing import Any, Mapping, Optional

import httpx

from ..addr import address
from ..config import ConfigError, Entry, read_secret
from ..events import Event
from . import register
from .discord_render import ICONS

log = logging.getLogger(__name__)
API = "https://api.telegram.org"
TEXT_MAX = 4096


class TelegramError(Exception):
    def __init__(self, description: str, code: Optional[int] = None, retry_after: Optional[float] = None) -> None:
        super().__init__(description)
        self.code, self.retry_after = code, retry_after


def parse_ids(*sources: Any) -> set[str]:
    """Numeric user ids from strings ("1, 2;3") and lists. Anything that is not a number is dropped."""
    out: set[str] = set()
    for source in sources:
        items = source if isinstance(source, (list, tuple, set)) else re.split(r"[\s,;]+", str(source or ""))
        out.update(str(i).strip() for i in items if str(i).strip().isdigit())
    return out


def render_text(event: Event) -> str:
    icon = ICONS.get(event.type, "")
    title = (icon + " " if icon else "") + (event.title or event.type.replace("_", " ").capitalize())
    text = f"{title}\n\n{event.text}" if event.text else title
    return text if len(text) <= TEXT_MAX else text[: TEXT_MAX - 3].rstrip() + "..."


class TelegramChannel:
    name = "telegram"

    def __init__(self, entry: Entry) -> None:
        self.settings: Mapping[str, Any] = entry.settings
        self.addr = address(self.name)              # `build` overwrites it with this bot's address
        self.token_env = str(entry.settings.get("token_env") or "TELEGRAM_TOKEN")
        self.ids_env = str(entry.settings.get("allowed_user_ids_env") or "TELEGRAM_AUTH_USER_ID")
        self.retries = int(entry.settings.get("retries", 3))
        self.allowed: set[str] = set()
        self.bot_name = ""
        self._token = ""
        self._http: Optional[httpx.AsyncClient] = None
        self._task: Optional[asyncio.Task] = None
        self._core: Any = None
        self._offset = 0
        self._reported: dict[str, float] = {}

    # API ------------------------------------------------------------------------
    async def _api(self, method: str, params: Optional[dict] = None, http_timeout: float = 20.0) -> Any:
        """The ONLY way out to Telegram. Any call that names a chat is refused unless that chat is the
        private chat of an allowed user (in Telegram a private chat id equals the user id). So even a
        bug elsewhere in this module cannot make the bot write to anyone who is not on the list."""
        params = params or {}
        if "chat_id" in params and not self._may_write_to(str(params["chat_id"])):
            log.error("blocked a Telegram call to a chat that is not one of this bot's people",
                      extra={"method": method, "chat_id": str(params["chat_id"])})
            raise TelegramError("blocked: the chat is not on the allowlist", code=None)
        return await self._transport(method, params, http_timeout)

    def _may_write_to(self, chat_id: str) -> bool:
        """The guard's question: is this chat one of THIS bot's own people?

        `self.allowed` comes from the environment or a file and is read at startup. `core.people`
        also holds the roles given in the config and from chat, which can change while running --
        an admin added from chat has to be reachable, or `direct` approvals could never reach him.
        Anyone else is refused, so a bug elsewhere still cannot make the bot write to a stranger.
        """
        if chat_id in self.allowed:
            return True
        people = getattr(self._core, "people", None) if self._core is not None else None
        return people is not None and people.knows(self.addr, chat_id)

    async def _transport(self, method: str, params: dict, http_timeout: float = 20.0) -> Any:
        """One Bot API call. The URL contains the token, so it is never logged or put into errors."""
        assert self._http is not None
        response = await self._http.post(f"{API}/bot{self._token}/{method}", json=params, timeout=http_timeout)
        try:
            data = response.json()
        except ValueError:
            raise TelegramError(f"non-JSON answer (HTTP {response.status_code})", response.status_code) from None
        if not data.get("ok"):
            raise TelegramError(str(data.get("description") or "error"), data.get("error_code"),
                                (data.get("parameters") or {}).get("retry_after"))
        return data.get("result")

    async def _retry(self, method: str, params: dict) -> Any:
        delay = 2.0
        for attempt in range(1, self.retries + 1):
            try:
                return await self._api(method, params)
            except TelegramError as exc:
                retryable = exc.code == 429 or (exc.code or 0) >= 500
                if not retryable or attempt == self.retries:
                    raise
                wait = float(exc.retry_after or delay)
            except httpx.HTTPError as exc:
                if attempt == self.retries:
                    raise TelegramError(f"network error ({type(exc).__name__})") from None
                wait = delay
            log.warning("telegram %s failed, retrying", method, extra={"attempt": attempt})
            await asyncio.sleep(wait)
            delay *= 2.5

    # lifecycle ------------------------------------------------------------------
    async def start(self, core: Any) -> None:
        self._token = read_secret(self.token_env, str(self.settings.get("token_file") or ""), "Telegram token")
        if not self._token:
            raise ConfigError(f"Telegram is enabled but neither {self.token_env} nor its token_file has a value")
        self.allowed = parse_ids(read_secret(self.ids_env, str(self.settings.get("allowed_user_ids_file") or ""),
                                             "Telegram allowlist"),
                                 self.settings.get("allowed_user_ids") or [])
        if not self.allowed:
            raise ConfigError(
                f"Telegram is enabled but no allowed user id is set (environment variable {self.ids_env}). "
                "Refusing to start: nobody may talk to the bot unless listed."
            )
        self._core = core
        self._http = httpx.AsyncClient()
        try:
            me = await self._api("getMe")
        except TelegramError as exc:
            await self._close_http()
            raise ConfigError(f"Telegram login failed: {exc}") from None
        except httpx.HTTPError as exc:
            await self._close_http()
            raise ConfigError(f"Telegram is not reachable ({type(exc).__name__})") from None
        self.bot_name = me.get("username", "")
        log.info("telegram connected", extra={"bot": self.bot_name, "allowed_users": len(self.allowed)})
        try:
            await self._api("setMyCommands", {"commands": [
                {"command": "status", "description": "Turnstone, model and gateway health"},
                {"command": "sessions", "description": "Sessions that are running now"},
                {"command": "new", "description": "Start a session: /new engineer <task>"},
                {"command": "send", "description": "Message a session: /send <name>: <text>"},
                {"command": "approvals", "description": "Where approval cards go: group or direct"},
                {"command": "config", "description": "What the gateway is running on now"},
                {"command": "reload", "description": "Re-read the config file"},
                {"command": "help", "description": "How to use the commands"}]})
        except (TelegramError, httpx.HTTPError):
            log.warning("telegram command menu could not be set")
        self._task = asyncio.create_task(self._poll(), name="telegram-poll")

    async def _close_http(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._close_http()

    # outbound -------------------------------------------------------------------
    def _button_token(self, action: str, key: str) -> str:
        """Telegram allows 64 bytes of callback data; store the real (action, key) under a random token."""
        token = secrets.token_hex(8)
        state = self._core.state
        state.kv_set("tgcb:" + token, json.dumps([action, key]))
        tokens = json.loads(state.kv_get("tgkey:" + key, "[]")) + [token]
        state.kv_set("tgkey:" + key, json.dumps(tokens))
        return token

    def _forget_buttons(self, key: str) -> None:
        state = self._core.state
        for token in json.loads(state.kv_get("tgkey:" + key, "[]")):
            state.kv_delete("tgcb:" + token)
        state.kv_delete("tgkey:" + key)

    async def send(self, event: Event) -> str:
        params: dict[str, Any] = {"text": render_text(event), "disable_web_page_preview": True}
        if event.actions and event.key:
            params["reply_markup"] = {"inline_keyboard": [[
                {"text": a.label, "callback_data": self._button_token(a.id, event.key)} for a in event.actions]]}
        direct = self._core.direct_to(self.addr, event) if self._core is not None else []
        everyone = sorted(self.allowed | self._known())
        if direct:
            refs = await self._deliver(direct, params)
            if refs:
                return ",".join(refs)
            log.warning("telegram direct delivery reached no admin, sending to everyone instead",
                        extra={"addr": self.addr, "admins": len(direct)})
            params["text"] = (params["text"] + "\n\nThis was meant for the admins only, but none of them "
                              "could be reached privately, so it went to everyone.")
        refs = await self._deliver(everyone, params)
        if not refs:
            raise TelegramError("delivery failed for every allowed user")
        return ",".join(refs)

    def _known(self) -> set[str]:
        """Ids this bot has learned from the config or from chat, on top of the startup allowlist."""
        people = getattr(self._core, "people", None) if self._core is not None else None
        if people is None:
            return set()
        return people.admins(self.addr) | people.users(self.addr)

    async def _deliver(self, user_ids: list[str], params: dict) -> list[str]:
        """Send one message to each id. Returns the refs that worked; a failed id is logged, not raised."""
        refs = []
        for user_id in user_ids:
            try:
                message = await self._retry("sendMessage", {**params, "chat_id": int(user_id)})
                refs.append(f"{user_id}:{message['message_id']}")
            except (TelegramError, ValueError) as exc:
                hint = " (the user must open the bot and press Start once)" if getattr(exc, "code", None) == 403 else ""
                log.warning("telegram delivery failed%s", hint, extra={"user_id": user_id, "error": str(exc)[:120]})
        return refs

    async def update(self, ref: str, event: Event) -> None:
        text = render_text(event)
        for part in ref.split(","):
            chat_id, _, message_id = part.partition(":")
            if not self._may_write_to(chat_id):
                continue                                     # this user was removed from the list since the message was sent
            try:
                await self._retry("editMessageText", {"chat_id": int(chat_id), "message_id": int(message_id),
                                                      "text": text, "disable_web_page_preview": True})
            except TelegramError as exc:
                if "not modified" not in str(exc):
                    log.warning("telegram edit failed", extra={"user_id": chat_id, "error": str(exc)[:120]})
        if event.key:
            self._forget_buttons(event.key)

    # inbound --------------------------------------------------------------------
    async def _poll(self) -> None:
        while True:
            try:
                updates = await self._api(
                    "getUpdates",
                    {"offset": self._offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                    http_timeout=40.0,
                )
                for update in updates or []:
                    self._offset = max(self._offset, int(update.get("update_id", 0)) + 1)
                    try:
                        await self.handle_update(update)
                    except Exception as exc:
                        log.error("telegram update failed", extra={"error": type(exc).__name__})
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                if exc.code == 409:
                    log.error("another program is reading this Telegram bot's messages; buttons will not work here")
                    await asyncio.sleep(30)
                else:
                    log.warning("telegram polling error", extra={"error": str(exc)[:120]})
                    await asyncio.sleep(15 if exc.code == 401 else 5)
            except Exception as exc:
                log.warning("telegram polling error", extra={"error": type(exc).__name__})
                await asyncio.sleep(5)

    async def _command(self, user_id: str, text: str) -> str:
        from ..commands import parse_text_command
        commands = getattr(self._core, "commands", None)
        catalog = {"personas": [], "models": []}
        if commands is not None and text.lstrip("/").lower().startswith("new"):
            try:
                catalog = await commands.catalog()
            except Exception:
                catalog = commands.cached_catalog()
        name, args = parse_text_command(text, personas=tuple(p["name"] for p in catalog["personas"]),
                                        models=tuple(catalog["models"]))
        try:
            return await self._core.handle_command(self.addr, user_id, name, args)
        except Exception:
            log.exception("command failed")
            return "The command failed. Nothing else was changed."

    def _unauthorized(self, user_id: str, sender: Mapping[str, Any]) -> None:
        log.warning("telegram message from a user who is not allowed: ignored", extra={"user_id": user_id})
        now = time.time()
        if now - self._reported.get(user_id, 0) < 3600:
            return
        self._reported[user_id] = now
        who = sender.get("username") or sender.get("first_name") or "unknown"
        self._core.emit(Event(type="unauthorized_user", severity="warning", source="telegram",
                              title="Unauthorized Telegram user",
                              text=f"Telegram user {who} (id {user_id}) wrote to the bot. It was ignored, with no reply."))

    def _may_use(self, user_id: str) -> bool:
        """The allowlist, Turnstone's channel links, or either - see identity.py.

        Kept here rather than inlined so that the outbound allowlist guard above stays
        exactly what it was: this decides who may talk TO the bot, not where it writes.
        """
        on_allowlist = user_id in self.allowed
        if self._core is None:
            return on_allowlist
        return self._core.may_talk(self.addr, user_id, on_allowlist,
                                   str(self.settings.get("identity_source") or "both"))

    async def handle_update(self, update: Mapping[str, Any]) -> None:
        callback = update.get("callback_query")
        message = update.get("message")
        sender = ((callback or message or {}).get("from")) or {}
        user_id = str(sender.get("id", ""))
        if not self._may_use(user_id):
            self._unauthorized(user_id, sender)
            return                                           # no reply of any kind
        if callback:
            origin = (callback.get("message") or {}).get("chat") or {}
            if origin and (origin.get("type") != "private" or str(origin.get("id")) != user_id):
                return                                       # a button press from anywhere but the user's own chat
            stored = self._core.state.kv_get("tgcb:" + str(callback.get("data", "")))
            if stored is None:
                reply = "This button is no longer valid."
            else:
                action, key = json.loads(stored)
                try:
                    reply = await self._core.handle_action(self.addr, user_id, action, key)
                except Exception:
                    log.exception("handling a button press failed")
                    reply = "Something went wrong. Nothing was changed. Use the browser."
            await self._api("answerCallbackQuery", {"callback_query_id": callback.get("id"),
                                                    "text": reply[:190], "show_alert": True})
        elif message:
            chat = message.get("chat") or {}
            if chat.get("type") != "private" or str(chat.get("id")) != user_id:
                return                                       # groups are ignored, even with an allowed user in them
            text = str(message.get("text") or "").strip()
            if text.startswith("/"):
                reply = await self._command(user_id, text)
            else:
                reply = "Send /help to see what I understand."
            for start in range(0, len(reply), TEXT_MAX):
                await self._api("sendMessage", {"chat_id": int(user_id), "text": reply[start:start + TEXT_MAX],
                                                "disable_web_page_preview": True})


register("telegram", TelegramChannel)
