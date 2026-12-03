"""Commands a user can send from a messaging app. Channel-independent: channels only parse and display.

    help       what the commands are
    status     Turnstone, model and gateway health in a few lines
    sessions   what is running now
    new        start a session: kind (interactive | coordinator), agent type (persona), model, task text
    send       send a message to a running session
    admin      who may approve on this bot, and add or remove them (bot admins only)
    approvals  where approval cards go: the group, or privately to the admins (bot admins only)
    config     what the gateway is running on now, without any secret (bot admins only)
    reload     re-read the config file; says what took effect and what needs a restart (admins only)

Agent types and models are read from Turnstone, never hard-coded. Every command is written to the
audit log. Only allowlisted users reach this module (the channels check that).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Mapping, Optional

import httpx

from . import delivery, reload
from .addr import channel_of, label
from .config import Config
from .health import HealthState
from .people import ADMIN, USER
from .state import State
from .vendor.turnstone_mcp.client import TurnstoneError

log = logging.getLogger(__name__)
KINDS = ("interactive", "coordinator")
MAX_TEXT = 20_000


class CommandError(Exception):
    """A problem to show to the user as is."""


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def parse_text_command(text: str, kinds: tuple[str, ...] = KINDS, personas: tuple[str, ...] = (),
                       models: tuple[str, ...] = ()) -> tuple[str, dict]:
    """Telegram-style text -> (command, args).

        /status   /sessions   /help
        /new [interactive|coordinator] [agent type] [model=NAME] <task text>
        /send <session name or id>: <message>
    """
    text = (text or "").strip()
    head, _, rest = text.partition(" ")
    name = head.lstrip("/").split("@", 1)[0].lower()
    rest = rest.strip()
    if name in ("start",):
        name = "help"
    if name == "new":
        args: dict[str, str] = {}
        lowered_personas = {p.lower(): p for p in personas}
        lowered_models = {m.lower(): m for m in models}
        words = rest.split()
        while words:
            word = words[0]
            low = word.lower()
            if low in kinds and "kind" not in args:
                args["kind"] = low
            elif low in lowered_personas and "persona" not in args:
                args["persona"] = lowered_personas[low]
            elif low.startswith("model=") and "model" not in args:
                args["model"] = lowered_models.get(low[6:], word[6:])
            else:
                break
            words.pop(0)
        args["text"] = " ".join(words)
        return "new", args
    if name in ("mute", "unmute"):
        words = rest.split()
        args = {}
        if words and words[-1].isdigit():          # the LAST word is the time, if it is a number
            args["minutes"] = words.pop()
        args["session"] = " ".join(words)
        return name, args
    if name == "send":
        session, sep, message = rest.partition(":")
        if not sep:
            return "send", {"session": "", "text": ""}
        return "send", {"session": session.strip(), "text": message.strip()}
    if name == "admin":
        # /admin                      -> who may approve on this bot
        # /admin add|remove <id>      -> change it
        # /admin user <id>            -> make somebody a plain user (notifications only)
        words = rest.split()
        verb = words[0].lower() if words else ""
        return "admin", {"verb": verb, "who": words[1] if len(words) > 1 else ""}
    if name == "approvals":
        # /approvals                  -> where approval cards go now
        # /approvals group|direct     -> change it
        return "approvals", {"mode": rest.split()[0].lower() if rest.split() else ""}
    if name in ("reload", "config"):
        return name, {}
    return name, {}


class Commands:
    def __init__(self, cfg: Config, state: State, health: HealthState, client: Any, source: Any = None,
                 token: str = "") -> None:
        self.cfg, self.state, self.health, self.client, self.source = cfg, state, health, client, source
        self.mute = None                       # set by __main__ (mute.Mute)
        self.people = None                     # set by __main__ (people.People)
        self.reloader = None                   # set by __main__ (reload.Reloader)
        self._token = token
        self._catalog: Optional[dict] = None
        self._catalog_at = 0.0

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(getattr(self.client, method), *args, **kwargs)

    # catalog: what Turnstone offers -----------------------------------------------
    async def catalog(self, max_age: float = 300.0) -> dict:
        """{"personas": [{name, display_name, kinds, default}], "models": [...], "default_model": str}"""
        if self._catalog is not None and time.time() - self._catalog_at < max_age:
            return self._catalog
        personas_raw = await self._call("personas")
        models_raw = await self._call("models")
        personas = [{"name": p.get("name", ""), "display_name": (p.get("display_name") or p.get("name", "")).strip(),
                     "kinds": list(p.get("applies_to_kinds") or []), "default": bool(p.get("is_default"))}
                    for p in personas_raw.get("personas") or [] if p.get("name")]
        self._catalog = {"personas": personas,
                         "models": [m.get("alias", "") for m in models_raw.get("models") or [] if m.get("alias")],
                         "default_model": models_raw.get("default_alias", "")}
        self._catalog_at = time.time()
        return self._catalog

    def cached_catalog(self) -> dict:
        return self._catalog or {"personas": [], "models": [], "default_model": ""}

    async def live_sessions(self) -> list[dict]:
        rows = (await self._call("cluster_workstreams", per_page=200)).get("workstreams") or []
        return [r for r in rows if r.get("state") != "closed"]

    # entry point ------------------------------------------------------------------
    async def run(self, channel: str, user_id: str, name: str, args: Mapping[str, Any]) -> str:
        handler = {"help": self._help, "status": self._status, "sessions": self._sessions,
                   "new": self._new, "send": self._send,
                   "mute": self._mute, "unmute": self._unmute, "admin": self._admin,
                   "approvals": self._approvals, "reload": self._reload, "config": self._config}.get(name)
        if handler is None:
            return f"Unknown command '{name}'. Send /help for the list."
        actor = f"{channel}:{user_id}"
        try:
            reply = await handler(channel, {**args, "_user": user_id})
            outcome = "ok"
        except CommandError as exc:
            reply, outcome = str(exc), "refused"
        except TurnstoneError as exc:
            reply, outcome = f"Turnstone refused or is not reachable: {_clip(str(exc), 200)}", "error"
        except Exception as exc:                              # never show a traceback to the user
            log.exception("command failed", extra={"command": name})
            reply, outcome = f"The command failed ({type(exc).__name__}). Nothing else was changed.", "error"
        if name in ("new", "send", "mute", "unmute", "admin", "approvals", "reload"):
            detail = {k: _clip(str(v), 80) for k, v in args.items() if k != "text"}
            self.state.audit(actor, f"command:{name}", outcome, f"{detail} text={len(str(args.get('text', '')))} chars")
        log.info("command", extra={"command": name, "actor": actor, "outcome": outcome})
        return reply

    # managing the people of this bot ----------------------------------------------
    async def _admin(self, channel: str, args: dict) -> str:
        """Who may approve on THIS bot. Only one of its own admins may change that.

        There is no "first admin" case to handle: a bot with no admin does not start at all, so
        the first one always comes from the config file.
        """
        if self.people is None:
            raise CommandError("Managing the people of a bot is not available right now.")
        me = str(args.get("_user") or "")
        verb = str(args.get("verb") or "").strip().lower()
        who = str(args.get("who") or "").strip().lstrip("@")
        if not verb:
            return f"{label(channel)}:\n" + "\n".join(self.people.describe(channel))
        if not self.people.is_admin(channel, me):
            raise CommandError("Only an admin of this bot can change who may approve on it.")
        actor = f"{channel}:{me}"
        if verb == "add":
            return self.people.add(channel, who, ADMIN, actor)
        if verb == "user":
            return self.people.add(channel, who, USER, actor)
        if verb in ("remove", "rm", "del"):
            return self.people.remove(channel, who, actor)
        raise CommandError("Use /admin on its own to see the list, or /admin add <id>, "
                           "/admin user <id>, /admin remove <id>.")

    def _bot_settings(self, addr: str) -> dict:
        for at, _entry, bot in self.cfg.enabled_bots():
            if at == addr:
                return dict(bot.settings)
        return {}

    async def _approvals(self, channel: str, args: dict) -> str:
        """Where this bot's approval cards go: to the group, or privately to its admins."""
        want = str(args.get("mode") or "").strip().lower()
        settings = self._bot_settings(channel)
        now = delivery.mode(self.state, channel, settings)
        if not want:
            where = ("privately to the admins of this bot" if now == delivery.DIRECT
                     else "to the group, where everybody there can see them")
            return (f"Approvals on {label(channel)} go {where}.\n"
                    "Change it with /approvals group or /approvals direct.")
        if self.people is not None and not self.people.is_admin(channel, str(args.get("_user") or "")):
            raise CommandError("Only an admin of this bot can change where its approvals go.")
        if want not in delivery.MODES:
            raise CommandError(f"Say /approvals group or /approvals direct. Now: {now}.")
        return delivery.set_mode(self.state, channel, want, f"{channel}:{args.get('_user')}")

    # the config file --------------------------------------------------------------
    async def _reload(self, channel: str, args: dict) -> str:
        """Re-read the config file. Admin-only: it can change who may approve."""
        if self.reloader is None:
            raise CommandError("Reloading the config is not available right now.")
        me = str(args.get("_user") or "")
        if self.people is not None and not self.people.is_admin(channel, me):
            raise CommandError("Only an admin of this bot can re-read the config file.")
        return await self.reloader.run(f"{channel}:{me}")

    async def _config(self, channel: str, args: dict) -> str:
        """What the gateway is running on now. Read-only, and never shows a secret."""
        me = str(args.get("_user") or "")
        if self.people is not None and not self.people.is_admin(channel, me):
            raise CommandError("Only an admin of this bot can see the configuration.")
        core = getattr(self.reloader, "core", None) if self.reloader is not None else None
        lines = reload.describe(self.cfg, core)
        if self.cfg.path:
            lines.append(f"\nRead from {self.cfg.path}. /reload re-reads it.")
        return "\n".join(lines)

    # read-only commands -----------------------------------------------------------
    async def _help(self, channel: str, args: dict) -> str:
        if channel_of(channel) == "telegram":
            return ("Turnstone Gateway commands\n\n"
                    "/status - Turnstone, model and gateway health\n"
                    "/sessions - what is running now\n"
                    "/new [interactive|coordinator] [agent type] [model=NAME] <task>\n"
                    "   e.g. /new engineer Fix the failing build\n"
                    "   e.g. /new coordinator Plan the next chapter\n"
                    "/send <session name or id>: <message>\n"
                    "   e.g. /send Docs Index: continue with chapter 4\n"
                    "/mute [session] [minutes] - silence notifications ON THIS BOT ONLY; no session\n"
                    "   = everything here, no number = until you unmute. e.g. /mute 30\n"
                    "   To silence another app, open it and mute there.\n"
                    "/unmute [session] - let them through again, here\n"
                    "/admin - who may approve on this bot\n"
                    "/admin add <id> - make somebody an admin (may approve)\n"
                    "/admin user <id> - notifications only, no approvals\n"
                    "/admin remove <id> - take away every role here\n"
                    "/approvals - where approval cards go here\n"
                    "/approvals group|direct - to the group, or to the admins only\n"
                    "/config - what the gateway is running on now\n"
                    "/reload - re-read the config file\n"
                    "/help - this text\n\n"
                    "Agent types and models are listed by /status.")
        return ("**Turnstone Gateway commands**\n"
                "`/status` Turnstone, model and gateway health\n"
                "`/sessions` what is running now\n"
                "`/new` start a session: `task` (required), `kind`, `agent`, `model`, `name`\n"
                "`/send` send a message to a running session: `session`, `message`\n"
                "`/mute` silence notifications **on this bot only**: `session` and `minutes` are both optional\n"
                "`/unmute` let them through again, here\n"
                "`/admin` who may approve on this bot; `add` / `user` / `remove` an id to change it\n"
                "`/approvals` where approval cards go here; `group` or `direct` to change it\n"
                "`/config` what the gateway is running on now, without any secret\n"
                "`/reload` re-read the config file and say what took effect\n"
                "`/help` this text\n"
                "Agent types and models are offered as you type, and listed by `/status`.")

    async def _status(self, channel: str, args: dict) -> str:
        snap = await self._call("cluster_snapshot")
        nodes = snap.get("nodes") or []
        workers = [n for n in nodes if n.get("node_id") != "console"]
        up = [n for n in workers if n.get("reachable")]
        models = sorted({(n.get("health") or {}).get("model", "") for n in up} - {""})
        backend_bad = [n.get("node_id") for n in up if ((n.get("health") or {}).get("backend") or {}).get("status") not in (None, "ok", "up", "healthy")]
        states = (snap.get("overview") or {}).get("states") or {}
        busy = ", ".join(f"{v} {k}" for k, v in states.items() if v) or "nothing running"
        health = self.health.snapshot()
        failing = [name for name, c in health["checks"].items() if not c["ok"]]
        pending = len(getattr(self.source, "pending", {}) or {})
        cat = await self.catalog()
        lines = [
            f"Turnstone: {len(up)}/{len(workers)} nodes up" + (f", model backend problem on {', '.join(backend_bad)}" if backend_bad else ""),
            f"Model: {', '.join(models) or 'unknown'}",
            f"Sessions: {busy}",
            f"Waiting for your approval: {pending}",
            "Muted: " + ("; ".join(self.mute.describe()) if self.mute and self.mute.describe() else "nothing"),
            f"Gateway: {health['status']}" + (f" (failing: {', '.join(failing)})" if failing else ""),
            "Agent types: " + "; ".join(f"{'/'.join(p['kinds'])}: {p['name']}" + (" (default)" if p["default"] else "") for p in cat["personas"]),
            "Models: " + ", ".join(m + (" (default)" if m == cat["default_model"] else "") for m in cat["models"]),
        ]
        return "\n".join(lines)

    async def _sessions(self, channel: str, args: dict) -> str:
        rows = await self.live_sessions()
        if not rows:
            return "No sessions are running."
        lines = [f"- {_clip(r.get('name') or r.get('title') or '(no name)', 40)} | {r.get('kind', '?')}, {r.get('state', '?')} | id {str(r.get('id', ''))[:8]}"
                 for r in rows[:25]]
        if len(rows) > 25:
            lines.append(f"(+{len(rows) - 25} more)")
        return "\n".join(lines)

    # muting -----------------------------------------------------------------------
    async def _target(self, args: dict) -> tuple[str, str]:
        """("all", "") or (ws_id, session name) from the `session` argument."""
        wanted = str(args.get("session") or "").strip()
        if not wanted:
            return "all", ""
        session = await self.find_session(wanted)
        return str(session["id"]), str(session.get("name") or session.get("title") or "")

    @staticmethod
    def _minutes(args: dict) -> Optional[float]:
        raw = str(args.get("minutes") or "").strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            raise CommandError(f"'{raw}' is not a number of minutes.")

    @staticmethod
    def _number_in_the_session_field(args: dict) -> dict:
        """`/mute 2` in Discord puts the 2 in the session field, because minutes is a separate option.
        A session is never a bare number, so read it as the minutes (the owner's rule: a number alone = everything)."""
        session = str(args.get("session") or "").strip()
        if session.isdigit() and not str(args.get("minutes") or "").strip():
            return {**args, "session": "", "minutes": session}
        return args

    async def _mute(self, channel: str, args: dict) -> str:
        if self.mute is None:
            raise CommandError("Muting is not available right now.")
        args = self._number_in_the_session_field(args)
        target, name = await self._target(args)
        return self.mute.start(channel, target, name, self._minutes(args), f"{channel}:{args.get('_user', '')}")

    async def _unmute(self, channel: str, args: dict) -> str:
        if self.mute is None:
            raise CommandError("Muting is not available right now.")
        note = " (a number of minutes means nothing for /unmute, so it was ignored)" if args.get("minutes") else ""
        wanted = str(args.get("session") or "").strip()
        if wanted:
            target, _ = await self._target(args)
        else:
            target = "all"
        return await self.mute.stop(channel, target, f"{channel}:{args.get('_user', '')}") + note

    # write commands ---------------------------------------------------------------
    async def _new(self, channel: str, args: dict) -> str:
        text = str(args.get("text") or "").strip()
        if not text:
            raise CommandError("Give the task text. Example: /new engineer Fix the failing build")
        if len(text) > MAX_TEXT:
            raise CommandError(f"The task text is too long ({len(text)} characters; the limit is {MAX_TEXT}).")
        cat = await self.catalog()
        kind = str(args.get("kind") or "").strip().lower()
        if kind and kind not in KINDS:
            raise CommandError(f"Unknown kind '{kind}'. Use interactive or coordinator.")
        wanted = str(args.get("persona") or "").strip().lower()
        persona = None
        if wanted:
            persona = next((p for p in cat["personas"] if wanted in (p["name"].lower(), p["display_name"].lower())), None)
            if persona is None:
                raise CommandError(f"Unknown agent type '{wanted}'. Available: " + ", ".join(p["name"] for p in cat["personas"]))
            if kind and kind not in persona["kinds"]:
                raise CommandError(f"Agent type '{persona['name']}' is for {' / '.join(persona['kinds'])} sessions, not for {kind}.")
            kind = kind or (persona["kinds"][0] if persona["kinds"] else "interactive")
        kind = kind or "interactive"
        if persona is None:
            persona = next((p for p in cat["personas"] if p["default"] and kind in p["kinds"]), None)
        persona_name = persona["name"] if persona else ""
        model = str(args.get("model") or "").strip()
        note = ""
        if model:
            match = next((m for m in cat["models"] if m.lower() == model.lower()), None)
            if match is None:
                raise CommandError(f"Unknown model '{model}'. Available: " + ", ".join(cat["models"]))
            model = match
            if kind == "coordinator":
                model, note = "", " The model choice was ignored: a coordinator always uses Turnstone's coordinator model."
        name = _clip(str(args.get("name") or "").strip() or text, 60)
        if kind == "coordinator":
            ws_id = await self._create_coordinator(name, persona_name, text)
        else:
            answer = await self._call("new_session", name, text, persona_name, model)
            ws_id = str(answer.get("correlation_id") or "")
        described = f"{kind}, agent type {persona_name or 'default'}" + (f", model {model}" if model else "")
        return (f"Started: \"{name}\" ({described}), id {ws_id[:8] or '?'}.{note}\n"
                "You will get a message when it finishes or needs an approval.")

    async def _create_coordinator(self, name: str, persona: str, text: str) -> str:
        """`POST /workstreams/new` is not in the vendored client (it only creates node sessions)."""
        url = self.cfg.turnstone.url + "/v1/api/workstreams/new"
        headers = {"Authorization": "Bearer " + self._token}
        async with httpx.AsyncClient(verify=self.cfg.turnstone.verify_tls, timeout=30) as http:
            response = await http.post(url, headers=headers, json={"name": name, "persona": persona, "initial_message": text})
        if response.status_code == 429:
            raise CommandError("Turnstone has reached its limit of active coordinators. Close one in the browser and try again.")
        if response.status_code >= 400:
            try:
                reason = response.json().get("error", "")
            except ValueError:
                reason = ""
            raise TurnstoneError(f"HTTP {response.status_code} {_clip(str(reason), 150)}", status=response.status_code)
        return str(response.json().get("ws_id") or "")

    async def find_session(self, query: str) -> dict:
        query = (query or "").strip().rstrip(":").strip()   # people type "Name:" out of Telegram habit
        if not query:
            raise CommandError("Say which session. Example: /send Docs Index: continue with chapter 4")
        rows = await self.live_sessions()
        low = query.lower()
        by_id = [r for r in rows if str(r.get("id", "")).startswith(low)] if len(low) >= 4 else []
        exact = [r for r in rows if (r.get("name") or "").lower() == low]
        partial = [r for r in rows if low in (r.get("name") or r.get("title") or "").lower()]
        matches = by_id or exact or partial
        if not matches:
            raise CommandError(f"No running session matches '{query}'. Send /sessions to see what is running.")
        if len(matches) > 1:
            listing = "; ".join(f"{_clip(r.get('name') or '', 30)} (id {str(r.get('id', ''))[:8]})" for r in matches[:6])
            raise CommandError(f"'{query}' matches {len(matches)} sessions: {listing}. Use the id.")
        return matches[0]

    async def _send(self, channel: str, args: dict) -> str:
        text = str(args.get("text") or "").strip()
        if not text:
            raise CommandError("Give the message. Example: /send Docs Index: continue with chapter 4")
        session = await self.find_session(str(args.get("session") or ""))
        await self._call("send", session["id"], text, routed=session.get("kind") != "coordinator")
        return f"Sent to \"{_clip(session.get('name') or '', 40)}\" ({session.get('kind')}, id {str(session['id'])[:8]})."
