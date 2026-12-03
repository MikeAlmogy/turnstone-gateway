"""Who a chat id belongs to, according to Turnstone.

Turnstone already records the link between a messaging account and a user:
`POST /v1/api/admin/users/{user_id}/channels` stores "this Discord id is the owner".
So the gateway keeps no list of people of its own - it reads Turnstone's, and
identity and authorisation stay one question with one answer.

There is no endpoint that answers "which user owns this chat id", only the
per-user list, so the whole set is fetched and held in memory. It changes when
somebody is added or removed, which is rare, so a periodic refresh is enough.

Deny by default: an id that is not in the map belongs to nobody and the gateway
must not talk to it. A refresh that fails keeps the last good map rather than
emptying it, because emptying it would lock everyone out at the worst possible
moment. A map that was never loaded stays empty, so a gateway that cannot reach
Turnstone at startup talks to nobody rather than to everybody.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from .config import Config

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Person:
    """A Turnstone user, as far as the gateway needs to know them."""

    user_id: str
    username: str
    display_name: str

    def label(self) -> str:
        return self.display_name or self.username or self.user_id[:8]


class DirectoryError(Exception):
    """Turnstone could not be asked who is who."""


class Directory:
    def __init__(self, cfg: Config, token: str, refresh_seconds: float = 300.0) -> None:
        self.cfg = cfg
        self._token = token
        self.refresh_seconds = refresh_seconds
        self._by_chat: dict[tuple[str, str], Person] = {}
        self._people: dict[str, Person] = {}
        self._chats: dict[str, list[tuple[str, str]]] = {}
        self.last_ok: float = 0.0
        self.last_error: str = ""
        self._task: Optional[asyncio.Task] = None

    # ----- what callers ask -----

    def user_for(self, channel: str, chat_id: str) -> Optional[Person]:
        """The person that chat id belongs to, or None - and None means do not talk to them."""
        return self._by_chat.get((str(channel).strip().lower(), str(chat_id).strip()))

    def knows(self, channel: str, chat_id: str) -> bool:
        return self.user_for(channel, chat_id) is not None

    def chats_for(self, user_id: str, channel: str = "") -> list[tuple[str, str]]:
        """Every chat id a person can be reached on, optionally only on one channel."""
        found = self._chats.get(user_id, [])
        return [c for c in found if not channel or c[0] == str(channel).strip().lower()]

    def person(self, user_id: str) -> Optional[Person]:
        return self._people.get(user_id)

    def loaded(self) -> bool:
        return self.last_ok > 0

    def count(self) -> int:
        return len(self._by_chat)

    def age(self) -> float:
        """Seconds since the map was last read successfully; infinite if it never was."""
        return time.time() - self.last_ok if self.last_ok else float("inf")

    # ----- reading it from Turnstone -----

    async def refresh(self) -> int:
        """Rebuild the map. Either it is replaced whole or the old one is kept untouched."""
        base = self.cfg.turnstone.url + "/v1/api"
        headers = {"Authorization": "Bearer " + self._token}
        by_chat: dict[tuple[str, str], Person] = {}
        people: dict[str, Person] = {}
        chats: dict[str, list[tuple[str, str]]] = {}

        async with httpx.AsyncClient(verify=self.cfg.turnstone.verify_tls, timeout=30) as http:
            answer = await http.get(base + "/admin/users", headers=headers)
            if answer.status_code in (401, 403):
                raise DirectoryError(
                    "the gateway's Turnstone token may not list users (it needs the admin.users "
                    "permission), so it cannot tell who a Discord or Telegram account belongs to")
            if answer.status_code >= 400:
                raise DirectoryError(f"GET /admin/users answered HTTP {answer.status_code}")

            for row in answer.json().get("users", []):
                user_id = str(row.get("user_id") or "").strip()
                if not user_id:
                    continue
                who = Person(user_id=user_id,
                             username=str(row.get("username") or ""),
                             display_name=str(row.get("display_name") or ""))
                people[user_id] = who

                links = await http.get(base + f"/admin/users/{user_id}/channels", headers=headers)
                if links.status_code >= 400:
                    raise DirectoryError(
                        f"GET /admin/users/{user_id[:8]}/channels answered HTTP {links.status_code}")
                for link in links.json().get("channels", []):
                    channel = str(link.get("channel_type") or "").strip().lower()
                    chat_id = str(link.get("channel_user_id") or "").strip()
                    if not channel or not chat_id:
                        continue
                    key = (channel, chat_id)
                    taken = by_chat.get(key)
                    if taken is not None and taken.user_id != user_id:
                        # Turnstone should not allow this, but if it happens the gateway must not
                        # guess which person a decision belongs to.
                        log.warning("one chat id is linked to two Turnstone users; keeping neither",
                                    extra={"channel": channel, "first": taken.user_id[:8],
                                           "second": user_id[:8]})
                        del by_chat[key]
                        chats[taken.user_id] = [c for c in chats.get(taken.user_id, []) if c != key]
                        continue
                    by_chat[key] = who
                    chats.setdefault(user_id, []).append(key)

        self._by_chat, self._people, self._chats = by_chat, people, chats
        self.last_ok = time.time()
        self.last_error = ""
        return len(by_chat)

    # ----- keeping it current -----

    async def start(self) -> None:
        try:
            await self.refresh()
            log.info("directory loaded",
                     extra={"links": self.count(), "people": len(self._people)})
        except Exception as exc:                                  # noqa: BLE001 - reported, not raised
            self.last_error = str(exc)[:200]
            log.error("the directory could not be read; until this is fixed the gateway knows nobody "
                      "and will not answer anyone", extra={"error": self.last_error})
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.refresh_seconds)
            try:
                before = self.count()
                now = await self.refresh()
                if now != before:
                    log.info("the directory changed", extra={"links": now, "was": before})
            except asyncio.CancelledError:
                raise
            except Exception as exc:                              # noqa: BLE001 - keep the old map
                self.last_error = str(exc)[:200]
                log.warning("the directory could not be refreshed; keeping the one we have",
                            extra={"error": self.last_error, "age_seconds": round(self.age())})

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
