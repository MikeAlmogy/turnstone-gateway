"""Acting on an approval. This is the ONLY place in the gateway that writes a decision to Turnstone.

Rules from the plan, enforced here:
- The gateway never decides by itself. Something only happens when an allowlisted person taps a button.
  There is no timeout path, no "deny on restart", no automatic anything.
- A decision always names its `cycle_id`, so a late tap can never resolve a newer request.
- A decision is submitted under the token of whoever pressed, once per-user tokens are
  configured (v2.0 step 3). Nobody is ever answered as somebody else: no token, no decision.
- `always` is a lasting rule, so it needs a second tap and is reported separately.
- A judge "deny" can be overruled, but only with a second tap.
- Every decision, refusal and failure goes into the audit log.

The vendored TurnstoneMCP client deliberately refuses to send `always`, so the call is made here with httpx.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

import httpx

from .addr import channel_of
from .config import Config
from .events import Event
from .state import State
from .turnstone import initiator_of

log = logging.getLogger(__name__)

APPROVE, DENY, ALWAYS = "approve", "deny", "always"
CONFIRM_SECONDS = 120.0
_DENY_WORDS = ("deny", "reject", "block", "refuse")
_NOT_YOUR_RUN = ("'Always approve' is not available here: Turnstone allows it only to whoever started "
                 "this run, and that was someone else (for example another API client). Nothing was changed and "
                 "the request is still waiting. Press Approve, or ask them to set Always.")


class ApprovalHandler:
    def __init__(self, cfg: Config, state: State, source: Any, token: str, core: Any,
                 tokens: Any = None) -> None:
        self.cfg, self.state, self.source, self.core = cfg, state, source, core
        self._token = token
        self._tokens = tokens
        self._confirm: dict[tuple[str, str, str, str], float] = {}

    # the API call ---------------------------------------------------------------
    async def _post(self, ws_id: str, kind: str, cycle_id: str, approved: bool, always: bool,
                    token: str) -> tuple[int, dict]:
        """`token` is whoever pressed the button. It is never defaulted: see `_submitter`."""
        family = "/v1/api/workstreams/" if kind == "coordinator" else "/v1/api/route/workstreams/"
        url = f"{self.cfg.turnstone.url}{family}{ws_id}/approve"
        body = {"approved": approved, "always": always, "cycle_id": cycle_id}
        async with httpx.AsyncClient(verify=self.cfg.turnstone.verify_tls, timeout=30) as http:
            response = await http.post(url, headers={"Authorization": "Bearer " + token}, json=body)
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        return response.status_code, payload if isinstance(payload, dict) else {}

    # helpers --------------------------------------------------------------------
    async def _look(self, ws_id: str) -> tuple[Optional[dict], dict]:
        """(live block, persisted) of the session, or (None, {}) when it cannot be read."""
        try:
            detail = await self.source._call("ws_detail", ws_id, 1)
        except Exception as exc:
            log.warning("could not read the session before deciding", extra={"ws_id": ws_id, "error": str(exc)[:120]})
            return None, {}
        return detail.get("live"), detail.get("persisted") or {}

    @staticmethod
    def _cycle(live: dict, cycle_id: str) -> Optional[dict]:
        for cycle in (live.get("pending_approval_details") or []) if live.get("pending_approval") else []:
            if cycle.get("cycle_id") == cycle_id:
                return cycle
        return None

    @staticmethod
    def _judge_says_deny(cycle: dict) -> bool:
        for item in cycle.get("items") or []:
            verdict = item.get("judge_verdict") or item.get("heuristic_verdict") or {}
            rec = str(verdict.get("recommendation") or verdict.get("verdict") or verdict.get("decision") or "").lower()
            if any(word in rec for word in _DENY_WORDS):
                return True
        return False

    @staticmethod
    def _tools(cycle: dict) -> str:
        names = sorted({i.get("func_name", "") for i in cycle.get("items") or []} - {""})
        return ", ".join(names) or "this tool"

    def _needs_confirmation(self, addr: str, user_id: str, action: str, key: str) -> bool:
        """True = ask; False = this is the second tap inside the window.

        The slot holds the bot, so a first tap on one bot is not the second tap on another.
        """
        slot = (addr, user_id, action, key)
        now = time.time()
        for old, when in list(self._confirm.items()):
            if now - when > CONFIRM_SECONDS:
                del self._confirm[old]
        if self._confirm.pop(slot, None) is not None:
            return False
        self._confirm[slot] = now
        return True

    def _submitter(self, addr: str, chat_id: str) -> tuple[str, str, str]:
        """Who this decision is submitted as: (turnstone user, token, refusal).

        Either a token or a refusal comes back, never both and never neither.

        With no tokens directory configured the gateway is single-user and keeps v1.0
        behaviour: its own token, which is the only person's token. Once per-user tokens are
        configured there is no fallback -- an unprovisioned person is refused rather than
        answered as somebody else.
        """
        # Turnstone's channel links key on the PLATFORM, not on the bot: a person is linked once
        # for Telegram, however many bots the gateway runs there. Passing the whole address here
        # would resolve nobody, and the failure would look like "the bot ignores me".
        platform = channel_of(addr)
        identity = getattr(self.core, "identity", None)
        who = getattr(identity, "who", None) if identity is not None else None
        person = who(platform, chat_id) if who is not None else None
        ts_user = person.user_id if person is not None else (
            identity.user_id(platform, chat_id) if identity is not None else "")
        if self._tokens is None or not self._tokens.active():
            return ts_user, self._token, ""
        if not ts_user:
            return "", "", ("I do not know who you are in Turnstone, so I cannot answer this as you. "
                            "Nothing was changed. Ask the admin to link this account to your Turnstone user.")
        # A Turnstone user id is a 32-character hex string, which is a miserable file name. The
        # username works too, so an operator can write `alex` instead of `2eb53c5f...`.
        token = self._tokens.for_user(ts_user)
        if not token and person is not None and person.username:
            token = self._tokens.for_user(person.username)
        if not token:
            name = (person.username if person is not None and person.username else ts_user)
            return ts_user, "", (f"No Turnstone token is set up for {name}, so I cannot answer this as you. "
                                 "Nothing was changed. Ask the admin, or use the browser.")
        return ts_user, token, ""

    # entry point ----------------------------------------------------------------
    def _note_first_tap(self, actor: str, action: str, key: str, tools: str) -> None:
        """A two-tap action asked for its second tap. Nothing was sent to Turnstone.

        Without this the first tap leaves no trace, so a tap that never arrived and a
        tap that was never confirmed look exactly the same afterwards."""
        self.state.audit(actor, f"approval:{action}", key, f"first tap, waiting for the second, tools: {tools}")
        log.info("first tap, waiting for the second", extra={"key": key, "action": action, "actor": actor})

    async def handle(self, addr: str, user_id: str, action: str, key: str) -> str:
        """`addr` is the bot the tap came from ("telegram/default")."""
        if action not in (APPROVE, DENY, ALWAYS):
            return "Unknown button."
        ws_id, _, cycle_id = key.partition(":")
        actor = f"{addr}:{user_id}"
        if not ws_id or not cycle_id:
            return "This button is broken; answer in the browser."

        # A user receives notifications only (ROLES UPDATE, 2026-11-17). The button cannot be
        # hidden from him -- Telegram and Discord render one keyboard for every viewer, and a
        # read-only group does not stop a tap, because a callback is not a message -- so the gate
        # is here, where the role is actually known.
        # No exception for a bot without admins: such a bot never starts (core._needs_an_admin),
        # so if we are here the bot has admins and this person is either one of them or not.
        people = getattr(self.core, "people", None)
        if people is not None and not people.is_admin(addr, user_id):
            self.state.audit(actor, f"approval:{action}", key, "refused: not an admin of this bot")
            log.warning("tap by somebody who is not an admin of this bot",
                        extra={"key": key, "actor": actor})
            return ("Only an admin of this bot can answer approvals. Nothing was changed. "
                    f"An admin can add you with /admin add {user_id}.")

        ts_user, submit_token, refusal = self._submitter(addr, user_id)
        if refusal:
            self.state.audit(actor, f"approval:{action}", key, "refused: no Turnstone token for the person who pressed")
            log.warning("tap with no token for the presser", extra={"key": key, "actor": actor, "user": ts_user})
            return refusal

        live, persisted = await self._look(ws_id)
        if live is None:
            self.state.audit(actor, f"approval:{action}", key, "refused: session unreadable")
            return "I cannot reach that session right now. Nothing was changed. Try the browser."
        cycle = self._cycle(live, cycle_id)
        if cycle is None:
            await self._mark_handled(key, "This approval was already handled elsewhere.")
            self.state.audit(actor, f"approval:{action}", key, "refused: no longer pending")
            return "Too late: this approval was already handled. Nothing was changed."

        kind = persisted.get("kind") or (self.source.sessions.get(ws_id) or {}).get("kind") or "interactive"
        tools = self._tools(cycle)

        if action == ALWAYS:
            owner = persisted.get("user_id") or ""
            # Whose sessions an `always` rule may cover: the presser's own, once per-user tokens
            # exist; before that the gateway's user, which was the only person there was.
            per_user = self._tokens is not None and self._tokens.active()
            mine = ts_user if per_user else self.source.user_id
            if not mine or owner != mine:
                self.state.audit(actor, "approval:always", key, "refused: session belongs to another user")
                return ("'Always approve' only works on sessions started by your own Turnstone user. "
                        "Use Approve for this one.")
            starter = initiator_of(cycle)
            if starter and starter != mine:
                self.state.audit(actor, "approval:always", key, "refused: run started by another principal")
                return _NOT_YOUR_RUN
            if self._needs_confirmation(addr, user_id, action, key):
                self._note_first_tap(actor, action, key, tools)
                return (f"This approves {tools} now AND for every future call of {tools} in sessions of your "
                        f"Turnstone user. Press 'Always approve' again within 2 minutes to confirm.")
        elif action == APPROVE and self._judge_says_deny(cycle):
            if self._needs_confirmation(addr, user_id, action, key):
                self._note_first_tap(actor, action, key, tools)
                return ("The judge recommended DENY for this one. Press 'Approve' again within 2 minutes to "
                        "approve it anyway.")

        approved = action in (APPROVE, ALWAYS)
        always = action == ALWAYS
        status, payload = await self._post(ws_id, kind, cycle_id, approved, always, submit_token)

        if status == 200:
            platform = channel_of(addr)
            where = {"discord": "Discord", "telegram": "Telegram"}.get(platform, platform)
            word = {APPROVE: "Approved", DENY: "Denied", ALWAYS: "Approved (always)"}[action]
            self.state.audit(actor, f"approval:{action}", key,
                             f"ok as {ts_user or 'the gateway user'}, tools: {tools}"
                             + (" ALWAYS RULE CREATED" if always else ""))
            log.info("decision sent to Turnstone",
                     extra={"key": key, "action": action, "actor": actor, "submitted_as": ts_user})
            await self._mark_handled(key, f"{word} by you from {where}.")
            if always:
                self.core.emit(Event(
                    type="always_rule_created", severity="warning", source=ws_id,
                    title="Standing approval created",
                    text=(f"You chose 'Always approve' for {tools}. From now on {tools} runs without asking, "
                          f"in sessions of your Turnstone user. Undo it in the Turnstone console."),
                    data={"ws_id": ws_id, "cycle_id": cycle_id, "tools": tools, "actor": actor}))
            return f"{word}. {tools} may now run." if approved else f"{word}. The agent gets a refusal and carries on."

        if status == 409:
            # 409 means two different things. Either the request was really answered already
            # (stale), or Turnstone refused THIS decision while the request still waits -- for
            # `always`, because the presser did not start the run. Treating the second as the
            # first deleted the card, and the next poll posted it again (2026-11-19 bug).
            error = str(payload.get("error") or "")
            again, _ = await self._look(ws_id)
            if again is not None and self._cycle(again, cycle_id) is not None:
                self.state.audit(actor, f"approval:{action}", key, f"refused: 409 while still pending: {error[:100]}")
                log.warning("Turnstone refused a decision on a request that is still waiting",
                            extra={"key": key, "action": action, "actor": actor, "reason": error[:120]})
                if always:
                    return _NOT_YOUR_RUN
                return (f"Turnstone refused this (409{': ' + error[:120] if error else ''}). "
                        "Nothing was changed and the request is still waiting.")
            current = payload.get("current_call_id") or ""
            self.state.audit(actor, f"approval:{action}", key, f"refused: stale (409) current={current[:12]}")
            await self._mark_handled(key, "This approval was already handled elsewhere.")
            return "Too late: Turnstone says this request was already answered. Nothing was changed."
        if status == 403:
            self.state.audit(actor, f"approval:{action}", key, "refused: 403 from Turnstone")
            return ("Turnstone refused: this account may not answer this approval. Nothing was changed. "
                    "Use the browser.")

        reason = str(payload.get("error") or "")[:120]
        self.state.audit(actor, f"approval:{action}", key, f"failed: HTTP {status} {reason}")
        log.error("decision was refused by Turnstone", extra={"key": key, "status": status, "reason": reason})
        return f"Turnstone refused (HTTP {status}{': ' + reason if reason else ''}). Nothing was changed. Use the browser."

    async def _mark_handled(self, key: str, text: str) -> None:
        """Edit the messages of this approval and forget it. Mirrors TurnstoneSource._handled."""
        self.source.pending.pop(key, None)
        self.source._save_pending()
        await self.core.update("approval_required", key,
                               Event(type="approval_handled", title="Approval handled", text=text,
                                     source=key.split(":")[0], key=key))
        self.core.state.forget_deliveries("approval_required", key)
