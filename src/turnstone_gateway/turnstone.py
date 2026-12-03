"""Turnstone, read side: watches every session and turns what happens into Events.

GET only. Nothing in this module can approve, deny or change anything in Turnstone.

How a waiting approval is found:
1. `GET /cluster/events` (SSE) reports each session's state change. `attention` is only a HINT:
   every tool call passes through it for a fraction of a second, even when auto-approved.
2. So after `debounce_seconds` the session's detail is read (`/cluster/ws/{id}/detail`). Only a
   cycle that is still in `pending_approval_details` then is announced.
3. Safety net: every `poll_seconds` the list of sessions in `attention` is polled, and every
   announced cycle is re-checked; a cycle that is gone was handled elsewhere -> the message is edited.

REST calls reuse the vendored TurnstoneMCP client (synchronous, run in a thread). The event
stream is read with our own async code, because that client has no streaming support.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import replace
from typing import Any, AsyncIterator, Callable, Optional

import httpx

from .config import Config
from .core import Core
from .events import Action, Event
from .health import HealthState
from .vendor.turnstone_mcp.client import TurnstoneClient, TurnstoneError
from .vendor.turnstone_mcp.config import load_settings

log = logging.getLogger(__name__)

ACTIVE = {"running", "thinking", "attention"}
_DENY_WORDS = ("deny", "reject", "block", "refuse")
_PENDING_KV = "turnstone.pending"


def build_client(cfg: Config, token: str, allow_write: bool = False) -> TurnstoneClient:
    verify = cfg.turnstone.verify_tls
    settings = load_settings({
        "TS_URL": cfg.turnstone.url,
        "TS_TOKEN": token,
        "TS_VERIFY": verify if isinstance(verify, str) else ("true" if verify else "false"),
    })
    return TurnstoneClient(settings, allow_write=allow_write)


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def judge_summary(cycle: dict) -> tuple[str, bool]:
    """(one line for the message, True when the judge recommends deny)."""
    recs, risks = [], []
    for item in cycle.get("items") or []:
        verdict = item.get("judge_verdict") or item.get("heuristic_verdict") or {}
        rec = str(verdict.get("recommendation") or verdict.get("verdict") or verdict.get("decision") or "").lower()
        if rec:
            recs.append(rec)
            risks.append(str(verdict.get("risk_level") or ""))
    deny = any(word in rec for rec in recs for word in _DENY_WORDS)
    if not recs:
        return ("Judge: still deciding" if cycle.get("judge_pending") else "Judge: no verdict"), False
    worst = next((r for r in recs if any(w in r for w in _DENY_WORDS)), None) or ("review" if "review" in recs else recs[0])
    risk = next((r for r in risks if r), "")
    line = f"Judge: {worst}" + (f", {risk} risk" if risk else "")
    if cycle.get("judge_pending"):
        line += " (preliminary)"
    return line, deny


def initiator_of(cycle: dict) -> str:
    """Who started the run this approval belongs to, when Turnstone says so; "" when unknown.

    Turnstone lets only that principal choose Approve + Always; anyone else is a peer and gets
    HTTP 409 (CrossPrincipalApprovalError). This is NOT the session owner: a run another client started in
    the owner's session belongs to that client. Turnstone carries it as `execution_principal_id` on the
    cycle or its verdicts; older builds or a judge that has not answered yet may not show it.
    """
    found = str(cycle.get("execution_principal_id") or "").strip()
    if found:
        return found
    for item in cycle.get("items") or []:
        for src in (item, item.get("judge_verdict") or {}, item.get("heuristic_verdict") or {}):
            found = str(src.get("execution_principal_id") or src.get("_principal_id") or "").strip()
            if found:
                return found
    return ""


def approval_event(ws_id: str, session: dict, cycle: dict, can_always: bool,
                   no_always_reason: str = "the session belongs to another user") -> Event:
    name = session.get("name") or session.get("title") or ws_id[:8]
    lines = []
    for item in (cycle.get("items") or [])[:4]:
        what = item.get("header") or item.get("approval_label") or item.get("func_name") or "tool call"
        lines.append(_clip(what.lstrip("? ").strip(), 160))
        verdict = item.get("judge_verdict") or item.get("heuristic_verdict") or {}
        why = verdict.get("intent_summary")
        if why:
            lines.append("Why: " + _clip(why, 140))
    extra = len(cycle.get("items") or []) - 4
    if extra > 0:
        lines.append(f"(+{extra} more tool calls)")
    judge_line, deny = judge_summary(cycle)
    lines.append(judge_line)
    confirm = "The judge recommended DENY. Approve anyway?" if deny else ""
    actions = [Action("approve", "Approve", "positive", confirm), Action("deny", "Deny", "danger")]
    if can_always:
        actions.append(Action("always", "Always approve", "default", confirm or "Always approve this tool from now on?"))
    else:
        lines.append(f"(Always approve is not available: {no_always_reason})")
    return Event(
        type="approval_required",
        title=f"Approval needed: {name}",
        text="\n".join(lines),
        severity="warning",
        source=ws_id,
        key=f"{ws_id}:{cycle.get('cycle_id', '')}",
        actions=tuple(actions),
        data={
            "ws_id": ws_id,
            "cycle_id": cycle.get("cycle_id", ""),
            "kind": session.get("kind", ""),
            "session": name,
            "judge_deny": deny,
            "can_always": can_always,
            "tools": [i.get("func_name", "") for i in cycle.get("items") or []],
        },
    )


LinesFactory = Callable[[], AsyncIterator[str]]


class TurnstoneSource:
    def __init__(self, cfg: Config, core: Core, health: HealthState, client: Any,
                 lines_factory: Optional[LinesFactory] = None, token: str = "") -> None:
        self.cfg, self.core, self.health, self.client = cfg, core, health, client
        self._token = token
        self._lines = lines_factory or self._http_lines
        self.user_id: Optional[str] = None
        self.sessions: dict[str, dict] = {}
        self.pending: dict[str, float] = {}          # "ws_id:cycle_id" -> first seen
        self._checking: set[str] = set()
        self._tasks: list[asyncio.Task] = []
        self._check_tasks: set[asyncio.Task] = set()
        stream = cfg.checks.get("event_stream")
        self.silence = float(stream.settings.get("silence_seconds", 15)) if stream else 15.0
        self.backoff_start, self.backoff_max = 1.0, 30.0
        try:
            self.pending = dict(json.loads(core.state.kv_get(_PENDING_KV, "{}")))
        except (ValueError, TypeError):
            self.pending = {}

    # lifecycle ------------------------------------------------------------------
    async def start(self) -> None:
        await self._whoami()
        self._tasks = [
            asyncio.create_task(self._stream_loop(), name="turnstone-stream"),
            asyncio.create_task(self._poll_loop(), name="turnstone-poll"),
        ]

    async def stop(self) -> None:
        for task in self._tasks + list(self._check_tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, *self._check_tasks, return_exceptions=True)
        self._tasks, self._check_tasks = [], set()

    # REST helpers ---------------------------------------------------------------
    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(getattr(self.client, method), *args, **kwargs)

    def _report_error(self, exc: Exception) -> None:
        status = getattr(exc, "status", None)
        if status in (401, 403):
            self.health.report("token_valid", False, _clip(str(exc), 120))
            self.health.report("turnstone_console", True, f"answers (HTTP {status})")
        else:
            self.health.report("turnstone_console", False, _clip(str(exc), 120))

    async def _whoami(self) -> None:
        try:
            who = await self._call("whoami")
        except TurnstoneError as exc:
            self._report_error(exc)
            return
        self.user_id = who.get("user_id")
        self.health.report("token_valid", True, f"user {who.get('username', '?')}")
        self.health.report("turnstone_console", True, "answers")

    # event stream ---------------------------------------------------------------
    async def _http_lines(self) -> AsyncIterator[str]:
        timeout = httpx.Timeout(10.0, read=self.silence)
        url = self.cfg.turnstone.url + "/v1/api/cluster/events"
        headers = {"Authorization": "Bearer " + self._token, "Accept": "text/event-stream"}
        async with httpx.AsyncClient(verify=self.cfg.turnstone.verify_tls, timeout=timeout) as http:
            async with http.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    raise TurnstoneError(f"event stream answered HTTP {response.status_code}", status=response.status_code)
                async for line in response.aiter_lines():
                    yield line

    async def _stream_loop(self) -> None:
        backoff = self.backoff_start
        while True:
            try:
                async for line in self._lines():
                    backoff = self.backoff_start
                    self.health.report("event_stream", True, "connected")
                    self.on_line(line)
                reason = "stream ended"
            except asyncio.CancelledError:
                raise
            except Exception as exc:                      # timeout, network, HTTP status, bad data
                reason = _clip(f"{type(exc).__name__}: {exc}", 120)
                if getattr(exc, "status", None) in (401, 403):
                    self.health.report("token_valid", False, reason)
            self.health.report("event_stream", False, reason)
            log.warning("event stream lost, reconnecting", extra={"reason": reason, "retry_in": backoff})
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self.backoff_max)

    def on_line(self, line: str) -> None:
        """One SSE line. Comment lines (`: ping`) only prove the stream is alive."""
        if not line.startswith("data:"):
            return
        try:
            data = json.loads(line[5:])
        except ValueError:
            log.warning("unreadable event line", extra={"line": line[:80]})
            return
        if isinstance(data, dict):
            self.on_event(data)

    def on_event(self, data: dict) -> None:
        kind = data.get("type")
        ws_id = data.get("ws_id") or ""
        if kind == "snapshot":
            self.sessions = {}
            for node in data.get("nodes") or []:
                for row in node.get("workstreams") or []:
                    self.sessions[row.get("id", "")] = {
                        "name": row.get("name") or row.get("title") or "",
                        "kind": row.get("kind", ""), "state": row.get("state", ""),
                        "user_id": row.get("user_id", ""), "parent": row.get("parent_ws_id") or "",
                        "changed": time.time(),
                    }
                    if row.get("state") == "attention":
                        self._schedule_check(row.get("id", ""))
        elif kind == "ws_created":
            self.sessions[ws_id] = {"name": data.get("name") or "", "kind": data.get("kind", ""), "state": "",
                                    "user_id": data.get("user_id", ""), "parent": data.get("parent_ws_id") or ""}
        elif kind == "ws_rename":
            self.sessions.setdefault(ws_id, {})["name"] = data.get("name") or ""
        elif kind == "ws_closed":
            self.sessions.pop(ws_id, None)
        elif kind == "cluster_state":
            session = self.sessions.setdefault(ws_id, {"name": "", "user_id": ""})
            previous = session.get("state", "")
            session["changed"] = time.time()
            session.update(state=data.get("state", ""), kind=data.get("kind") or session.get("kind", ""),
                           parent=data.get("parent_ws_id") or session.get("parent", ""))
            state = session["state"]
            if state == "attention":
                self._schedule_check(ws_id)
            elif state == "idle" and previous in ACTIVE:
                self._finished(ws_id, session, data.get("content") or "")
            elif state == "error" and previous != "error":
                self._failed(ws_id, session, data.get("content") or "")

    def _wanted(self, event_type: str, session: dict, default_children: bool) -> bool:
        entry = self.cfg.notifications.get(event_type)
        if entry is None or not entry.enabled:
            return False
        return bool(entry.settings.get("include_children", default_children)) or not session.get("parent")

    def _finished(self, ws_id: str, session: dict, content: str) -> None:
        if not self._wanted("job_finished", session, False):
            return
        name = session.get("name") or ws_id[:8]
        self.core.emit(Event(type="job_finished", title=f"Finished: {name}",
                             text=" ".join(content.split()) or "The session finished its turn.",
                             source=ws_id, data={"ws_id": ws_id, "session": name}))

    def _failed(self, ws_id: str, session: dict, content: str) -> None:
        if not self._wanted("job_failed", session, True):
            return
        name = session.get("name") or ws_id[:8]
        self.core.emit(Event(type="job_failed", title=f"Error: {name}", severity="critical",
                             text=" ".join(content.split()) or "The session reported an error. Open it in the browser.",
                             source=ws_id, data={"ws_id": ws_id, "session": name}))

    # approvals ------------------------------------------------------------------
    def _schedule_check(self, ws_id: str, debounce: Optional[float] = None, only_bot: str = "") -> None:
        if not ws_id or ws_id in self._checking:
            return
        self._checking.add(ws_id)
        delay = self.cfg.turnstone.debounce_seconds if debounce is None else debounce
        task = asyncio.create_task(self._delayed_check(ws_id, delay, only_bot), name=f"check-{ws_id[:8]}")
        self._check_tasks.add(task)
        task.add_done_callback(self._check_tasks.discard)

    async def _delayed_check(self, ws_id: str, delay: float, only_bot: str = "") -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await self.check(ws_id, only_bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("approval check failed", extra={"ws_id": ws_id})
        finally:
            self._checking.discard(ws_id)

    async def wait_checks(self) -> None:
        """Wait for the approval checks that are scheduled right now (used by tests)."""
        while self._check_tasks:
            await asyncio.gather(*list(self._check_tasks), return_exceptions=True)

    def _save_pending(self) -> None:
        self.core.state.kv_set(_PENDING_KV, json.dumps(self.pending))

    async def check(self, ws_id: str, only_bot: str = "") -> None:
        """Read one session's detail; announce cycles that really wait, close the ones that are gone.

        `only_bot` is set when one channel comes back from a mute: that channel missed the
        cards, the others already have them, so the re-announcement must not reach them again.
        """
        mine = {key for key in self.pending if key.startswith(ws_id + ":")}
        try:
            detail = await self._call("ws_detail", ws_id, 1)
        except TurnstoneError as exc:
            if getattr(exc, "status", None) == 404:
                await self._handled(mine, "The session no longer exists.")
            else:
                self._report_error(exc)
            return
        self.health.report("turnstone_console", True, "answers")
        live = detail.get("live")
        if live is None:                                   # owning node unreachable: we know nothing
            return
        persisted = detail.get("persisted") or {}
        session = self.sessions.setdefault(ws_id, {})
        session.setdefault("name", "")
        session["name"] = session["name"] or live.get("name") or persisted.get("name") or persisted.get("title") or ""
        session["kind"] = session.get("kind") or persisted.get("kind", "")
        owner = persisted.get("user_id") or session.get("user_id") or ""
        cycles = (live.get("pending_approval_details") or []) if live.get("pending_approval") else []
        current = set()
        for cycle in cycles:
            if not any(item.get("needs_approval", True) for item in cycle.get("items") or [{}]):
                continue
            key = f"{ws_id}:{cycle.get('cycle_id', '')}"
            current.add(key)
            if key not in self.pending:
                self.pending[key] = time.time()
                self._save_pending()
                starter = initiator_of(cycle)
                if not self.user_id or owner != self.user_id:
                    can_always, reason = False, "the session belongs to another user"
                elif starter and starter != self.user_id:
                    can_always, reason = False, ("this run was started by someone else (for example "
                                                 "another client); only they may choose it")
                else:
                    can_always, reason = True, ""
                event = approval_event(ws_id, session, cycle, can_always, reason)
                self.core.emit(replace(event, only_bot=only_bot) if only_bot else event)
                log.info("approval is waiting", extra={"ws_id": ws_id, "cycle_id": cycle.get("cycle_id")})
        await self._handled(mine - current, "Handled elsewhere (browser or another channel).")

    async def _handled(self, keys: set[str], text: str) -> None:
        for key in keys:
            self.pending.pop(key, None)
            await self.core.update("approval_required", key,
                                   Event(type="approval_handled", title="Approval handled", text=text,
                                         source=key.split(":")[0], key=key))
            self.core.state.forget_deliveries("approval_required", key)
            self.core.state.kv_delete("remind:" + key)
            log.info("approval no longer pending", extra={"key": key})
        if keys:
            self._save_pending()

    async def reannounce_pending(self, only_ws_id: Optional[str] = None, only_bot: str = "") -> int:
        """Forget what was delivered for every still-pending approval and announce it again.

        Used when a mute ends: the messages were never sent there, so the person must still be told.
        `only_bot` keeps both halves honest -- only that channel's delivery is forgotten, and
        only that channel is told again. Without it, a channel that was never muted would get a
        second copy of a card it is already showing.
        """
        keys = [k for k in self.pending if only_ws_id is None or k.startswith(only_ws_id + ":")]
        for key in keys:
            self.pending.pop(key, None)
            self.core.state.forget_deliveries("approval_required", key, only_bot)
        self._save_pending()
        for ws_id in {key.split(":")[0] for key in keys}:
            self._schedule_check(ws_id, debounce=0, only_bot=only_bot)
        return len(keys)

    def _remind(self) -> None:
        entry = self.cfg.notifications.get("approval_reminder")
        if entry is None or not entry.enabled:
            return
        after = float(entry.settings.get("after_minutes", 15)) * 60
        if after <= 0:
            return
        now = time.time()
        for key, first in list(self.pending.items()):
            waited = now - first
            if waited < after:
                continue
            last = float(self.core.state.kv_get("remind:" + key, "0") or 0)
            if now - max(last, first) < after:
                continue
            self.core.state.kv_set("remind:" + key, str(now))
            ws_id = key.split(":")[0]
            name = (self.sessions.get(ws_id) or {}).get("name") or ws_id[:8]
            minutes = int(waited // 60)
            self.core.emit(Event(
                type="approval_reminder", severity="warning", source=ws_id, key="remind:" + key,
                title=f"Still waiting: {name}",
                text=f"An approval has been waiting {minutes} minutes. Nothing happens until you answer it.",
                data={"ws_id": ws_id, "waited_minutes": minutes}))

    # safety-net poll ------------------------------------------------------------
    async def poll_once(self) -> None:
        if self.user_id is None:
            await self._whoami()
        try:
            rows = await self._call("cluster_workstreams", state="attention")
        except TurnstoneError as exc:
            self._report_error(exc)
            return
        self.health.report("turnstone_console", True, "answers")
        waiting = {row.get("id", "") for row in rows.get("workstreams") or []}
        for ws_id in waiting:
            self._schedule_check(ws_id)
        for ws_id in {key.split(":")[0] for key in self.pending} - waiting:
            self._schedule_check(ws_id, debounce=0)

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
                self._remind()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("poll failed")
            await asyncio.sleep(self.cfg.turnstone.poll_seconds)
