"""The two chat roles of one bot (ROLES SUMMARY, the owner 2026-11-17).

BOT ADMIN  receives approval requests, approves and denies, and may add or remove other bot admins
           and users **of his own bot** from chat.
USER       receives notifications only: no approval requests, no approve or deny. He can still mute
           for himself.

The CHANNEL ADMIN -- the sysadmin of the server and of Docker -- is deliberately absent. He works
through files and Docker and holds no chat id; the same person may of course also be a bot admin
under a chat id of his own.

**Where the truth lives.** `config.yaml` SEEDS the first admins (`bot_admin_id`) and users
(`allowed_user_ids`); the file stays the sysadmin's tool. Anything done from chat is written to the
gateway's own database, so it survives a restart.

A `revoked` row is how chat overrides a seed. Without it, an admin removed from chat would be back
at the next start, because the file is read every time: the removal has to be recorded, not just the
addition. `/config` shows where each id came from, so a sysadmin editing the file is never puzzled
by an id that the file says should be there.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from .addr import label
from .config import Config
from .state import State

log = logging.getLogger(__name__)

ADMIN, USER, REVOKED = "admin", "user", "revoked"
ROLES = (ADMIN, USER)


class People:
    def __init__(self, state: State, cfg: Config) -> None:
        self.state, self.cfg = state, cfg

    # what the config says -------------------------------------------------------
    def _bot_settings(self, addr: str) -> dict:
        for at, _entry, bot in self.cfg.enabled_bots():
            if at == addr:
                return dict(bot.settings)
        return {}

    def seeds(self, addr: str) -> tuple[set[str], set[str]]:
        """(admin ids, user ids) that come from the config file."""
        settings = self._bot_settings(addr)
        admins = {str(i) for i in settings.get("bot_admin_id") or []}
        users = {str(i) for i in settings.get("allowed_user_ids") or []}
        return admins, users - admins          # an admin is never also listed as a plain user

    # who they are now -----------------------------------------------------------
    def _resolve(self, addr: str) -> tuple[set[str], set[str]]:
        """(admins, users) after the chat changes are laid over the config seeds."""
        seed_admins, seed_users = self.seeds(addr)
        rows = self.state.people(addr)
        revoked = {uid for uid, role in rows.items() if role == REVOKED}
        admins = (seed_admins | {uid for uid, role in rows.items() if role == ADMIN}) - revoked
        users = (seed_users | {uid for uid, role in rows.items() if role == USER}) - revoked - admins
        return admins, users

    def admins(self, addr: str) -> set[str]:
        return self._resolve(addr)[0]

    def users(self, addr: str) -> set[str]:
        """Users only. An admin is not in here: ask `admins` for those."""
        return self._resolve(addr)[1]

    def is_admin(self, addr: str, user_id: str) -> bool:
        return str(user_id) in self.admins(addr)

    def knows(self, addr: str, user_id: str) -> bool:
        """Anyone this bot has a role for. Not the whole answer to "may you talk to me": the
        channel's own allowlist still counts, so this only ADDS people (see `Identity.may_use`)."""
        admins, users = self._resolve(addr)
        return str(user_id) in admins or str(user_id) in users

    def role_of(self, addr: str, user_id: str) -> str:
        admins, users = self._resolve(addr)
        uid = str(user_id)
        return ADMIN if uid in admins else (USER if uid in users else "")

    def source_of(self, addr: str, user_id: str) -> str:
        """Where this person's role came from, for `/config`: the file, or chat."""
        uid = str(user_id)
        if uid in self.state.people(addr):
            return "chat"
        seed_admins, seed_users = self.seeds(addr)
        return "config file" if uid in seed_admins or uid in seed_users else ""

    # changing it ----------------------------------------------------------------
    def add(self, addr: str, user_id: str, role: str, by: str) -> str:
        """Give somebody a role on this bot. The caller has already been checked as an admin."""
        uid = str(user_id).strip()
        if not uid.isdigit():
            return "Give the numeric id of the person. In Telegram, @userinfobot tells them theirs."
        if role not in ROLES:
            return f"Unknown role {role!r}. It is either admin or user."
        was = self.role_of(addr, uid)
        if was == role:
            return f"{uid} is already {role_word(role)} of {label(addr)}."
        self.state.set_person(addr, uid, role, by)
        self.state.audit(by, f"people:{role}", addr, f"added {uid}" + (f" (was {was})" if was else ""))
        log.info("role given", extra={"bot": addr, "user_id": uid, "role": role, "by": by})
        extra = (" He receives approval requests from now on and can approve them."
                 if role == ADMIN else " He receives notifications only, and cannot approve.")
        return f"{uid} is now {role_word(role)} of {label(addr)}.{extra}"

    def remove(self, addr: str, user_id: str, by: str) -> str:
        """Take every role away from somebody on this bot, config seed included."""
        uid = str(user_id).strip()
        was = self.role_of(addr, uid)
        if not was:
            return f"{uid} has no role on {label(addr)}, so there is nothing to remove."
        if was == ADMIN and self.admins(addr) == {uid}:
            # A bot with no admins can never answer an approval again, and no one left in chat
            # could undo it: it would have to be fixed in the file and restarted.
            return (f"{uid} is the only admin of {label(addr)}. Add another admin first, or this "
                    "bot would have nobody who can approve anything.")
        # A plain delete is not enough: the config file is read at every start, so a seeded id
        # would come back. The revoked row is the record of the decision.
        self.state.set_person(addr, uid, REVOKED, by)
        self.state.audit(by, "people:revoked", addr, f"removed {uid} (was {was})")
        log.info("role taken away", extra={"bot": addr, "user_id": uid, "was": was, "by": by})
        return f"{uid} is no longer {role_word(was)} of {label(addr)}."

    def describe(self, addr: str) -> list[str]:
        """One line per person, for `/config`, saying where the role came from."""
        admins, users = self._resolve(addr)
        lines = [f"admin {uid} ({self.source_of(addr, uid) or 'unknown'})" for uid in sorted(admins)]
        lines += [f"user  {uid} ({self.source_of(addr, uid) or 'unknown'})" for uid in sorted(users)]
        return lines or ["nobody yet"]


def role_word(role: str) -> str:
    return "an admin" if role == ADMIN else "a user"
