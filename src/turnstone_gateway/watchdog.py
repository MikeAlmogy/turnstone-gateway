"""Watching Turnstone and the model, and telling the person when something breaks.

Two parts:

1. **Probes** actively ask Turnstone something and write the answer into the health state.
   Each probe is one small registered function, so adding one means adding a function and a
   config entry under `checks:` - no change to anything else (the owner's modularity rule).

2. **Alerting** watches the health state (the probes' answers AND the results the rest of the
   gateway reports as it works: the event stream, the token, the channels, the state file) and
   decides when to say something. A check has to stay bad for `failures * interval_seconds`
   before a message goes out, so a blip or a restart of one node says nothing.

The alert state lives in the database, so restarting the gateway during an outage neither sends
the alert twice nor loses it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from .config import Config, Entry
from .events import Event
from .health import HealthState
from .state import State

log = logging.getLogger(__name__)

Probe = Callable[["Watchdog", Entry], Awaitable[tuple[bool, str]]]
_PROBES: dict[str, Probe] = {}

# which notification carries which check, and what to call it in the message
MEANING = {
    "turnstone_console": ("turnstone_down", "Turnstone"),
    "token_valid": ("turnstone_down", "The gateway's Turnstone token"),
    "event_stream": ("stream_lost", "The connection to Turnstone's event stream"),
    "cluster_nodes": ("turnstone_down", "Turnstone's nodes"),
    "model_backend": ("model_down", "The AI model"),
    "model_generates": ("model_down", "The AI model"),
    "judge_model": ("model_down", "The judge model"),
    "sessions_stuck": ("session_stuck", "A session"),
    "own_state": ("gateway_problem", "The gateway's own storage"),
}
DEFAULT_INTERVAL, DEFAULT_FAILURES, DEFAULT_REPEAT = 30.0, 3, 30.0

# When Turnstone itself is unreachable, every check that goes through it fails as well. Alerting on each
# of them would mean four messages for one outage, so a check can name the check it depends on: while that
# one is failing, this one stays quiet. `depends_on` in the config overrides it ("" = independent).
DEPENDS_ON = {"cluster_nodes": "turnstone_console", "model_backend": "turnstone_console",
              "event_stream": "turnstone_console", "sessions_stuck": "turnstone_console",
              "model_generates": "model_backend", "judge_model": "model_backend"}


def register(name: str, probe: Probe) -> None:
    _PROBES[name] = probe


def known_probes() -> list[str]:
    return sorted(_PROBES)


class Watchdog:
    def __init__(self, cfg: Config, state: State, health: HealthState, core: Any, source: Any) -> None:
        self.cfg, self.state, self.health, self.core, self.source = cfg, state, health, core, source
        self._tasks: list[asyncio.Task] = []

    # lifecycle ------------------------------------------------------------------
    async def start(self) -> None:
        for entry in self.cfg.enabled("checks"):
            probe = _PROBES.get(entry.name)
            if probe is not None:
                self._tasks.append(asyncio.create_task(self._probe_loop(entry, probe), name=f"probe-{entry.name}"))
        self._tasks.append(asyncio.create_task(self._alert_loop(), name="watchdog-alerts"))
        log.info("watchdog started", extra={"probes": [e.name for e in self.cfg.enabled("checks") if e.name in _PROBES],
                                            "watching": [e.name for e in self.cfg.enabled("checks")]})

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # probes ---------------------------------------------------------------------
    async def _probe_loop(self, entry: Entry, probe: Probe) -> None:
        interval = float(entry.settings.get("interval_seconds", DEFAULT_INTERVAL))
        while True:
            try:
                ok, detail = await probe(self, entry)
                self.health.report(entry.name, ok, detail)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("probe failed", extra={"check": entry.name})
                self.health.report(entry.name, False, f"{type(exc).__name__}: {exc}"[:120])
            await asyncio.sleep(max(5.0, interval))

    # alerting -------------------------------------------------------------------
    def _alert_state(self, name: str) -> dict:
        try:
            value = json.loads(self.state.kv_get("watchdog:" + name, "{}") or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _save_alert_state(self, name: str, value: Optional[dict]) -> None:
        if value is None:
            self.state.kv_delete("watchdog:" + name)
        else:
            self.state.kv_set("watchdog:" + name, json.dumps(value))

    def _enabled_for_alerts(self) -> list[Entry]:
        return [e for e in self.cfg.enabled("checks")]

    async def look(self) -> None:
        """One pass over the health state. Called every few seconds and by the tests."""
        checks = self.health.snapshot()["checks"]
        now = time.time()
        for entry in self._enabled_for_alerts():
            report = checks.get(entry.name)
            if report is None:
                continue                                    # nothing has reported this check yet
            state = self._alert_state(entry.name)
            if report["ok"]:
                if state.get("alerted_at"):
                    self._save_alert_state(entry.name, None)
                    self._say(entry, back=True, detail=report["detail"], bad_for=now - float(state["since"]))
                continue
            parent = entry.settings.get("depends_on", DEPENDS_ON.get(entry.name, ""))
            if parent and not checks.get(parent, {"ok": True})["ok"]:
                continue                                # the cause is reported by `parent`; one message is enough
            failures = int(entry.settings.get("failures", DEFAULT_FAILURES))
            interval = float(entry.settings.get("interval_seconds", DEFAULT_INTERVAL))
            after = max(0.0, failures * interval)
            bad_for = now - float(report["since"])
            if bad_for < after:
                continue
            repeat = float(entry.settings.get("repeat_minutes", DEFAULT_REPEAT)) * 60
            last = float(state.get("alerted_at") or 0)
            if last and (repeat <= 0 or now - last < repeat):
                continue
            self._save_alert_state(entry.name, {"alerted_at": now, "since": report["since"]})
            self._say(entry, back=False, detail=report["detail"], bad_for=bad_for, again=bool(last))

    def _say(self, entry: Entry, back: bool, detail: str, bad_for: float, again: bool = False) -> None:
        kind, what = MEANING.get(entry.name, ("gateway_problem", entry.name.replace("_", " ")))
        kind = str(entry.settings.get("notify") or kind)
        minutes = max(1, int(round(bad_for / 60)))
        if entry.name == "sessions_stuck":
            # Plain words for this one: "failing for 1 minute" read as if the session had only just broken.
            limit = int(float(entry.settings.get("after_minutes", 30)))
            if back:
                text = f"No session is stuck any more (the alert lasted about {minutes} minute" + ("s" if minutes != 1 else "") + ")."
                title, severity = "Back: no stuck session", "info"
            else:
                text = (f"No progress for over {limit} minutes, although it is still marked as running: "
                        f"{detail}\nThe number in brackets is how long it has not changed. "
                        "It may be a long task, or it may be stuck; look at it in the browser.")
                title, severity = ("Still stuck: session" if again else "Session may be stuck"), "warning"
            log.warning("watchdog alert" if not back else "watchdog recovery",
                        extra={"check": entry.name, "detail": detail[:120]})
            self.core.emit(Event(type=kind, title=title, text=text, severity=severity, source="watchdog",
                                 data={"check": entry.name, "ok": back, "minutes": minutes, "detail": detail}))
            return
        if back:
            text = f"{what} is working again, after about {minutes} minute" + ("s" if minutes != 1 else "") + "."
            title, severity = f"Back: {what}", "info"
        else:
            text = (f"{what} has been failing for about {minutes} minute" + ("s" if minutes != 1 else "") +
                    (f": {detail}" if detail else ".") + "\nAgents may be stopped until this is fixed.")
            title, severity = (f"Still failing: {what}" if again else f"Problem: {what}"), "critical"
        log.warning("watchdog alert" if not back else "watchdog recovery",
                    extra={"check": entry.name, "detail": detail[:120]})
        self.core.emit(Event(type=kind, title=title, text=text, severity=severity, source="watchdog",
                             data={"check": entry.name, "ok": back, "minutes": minutes, "detail": detail}))

    async def _alert_loop(self) -> None:
        while True:
            try:
                await self.look()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("the watchdog alert pass failed")
            await asyncio.sleep(10)


# ---------------------------------------------------------------- built-in probes
async def _nodes(watchdog: Watchdog, entry: Entry) -> tuple[bool, str]:
    """Are Turnstone's nodes reachable? (`cluster_nodes`)"""
    answer = await watchdog.source._call("cluster_nodes")
    nodes = answer.get("nodes") or []
    if not nodes:
        return False, "Turnstone reports no nodes at all"
    down = [n.get("node_id", "?") for n in nodes if not n.get("reachable")]
    if down:
        reason = next((n.get("reachable_reason") or "" for n in nodes if not n.get("reachable")), "")
        return False, f"{len(down)}/{len(nodes)} nodes unreachable: {', '.join(down)}" + (f" ({reason})" if reason else "")
    return True, f"{len(nodes)} nodes up"


async def _model(watchdog: Watchdog, entry: Entry) -> tuple[bool, str]:
    """Does each reachable node report a healthy model backend? (`model_backend`)"""
    answer = await watchdog.source._call("cluster_nodes")
    up = [n for n in answer.get("nodes") or [] if n.get("reachable")]
    if not up:
        return False, "no reachable node to ask"
    bad = []
    for node in up:
        health = node.get("health") or {}
        status = str((health.get("backend") or {}).get("status") or health.get("status") or "").lower()
        if status and status not in ("ok", "up", "healthy", "ready"):
            bad.append(f"{node.get('node_id', '?')}: {status}")
    if bad:
        return False, "; ".join(bad[:4])
    model = next((str((n.get("health") or {}).get("model") or "") for n in up), "")
    return True, f"{len(up)} nodes serving {model or 'the model'}"


async def _stuck(watchdog: Watchdog, entry: Entry) -> tuple[bool, str]:
    """A session busy for a long time without any state change. (`sessions_stuck`)"""
    after = float(entry.settings.get("after_minutes", 30)) * 60
    now = time.time()
    stuck = []
    for ws_id, session in (watchdog.source.sessions or {}).items():
        if session.get("state") not in ("running", "thinking"):
            continue
        changed = float(session.get("changed") or 0)
        if changed and now - changed >= after:
            stuck.append(f"{session.get('name') or ws_id[:8]} ({int((now - changed) // 60)} min)")
    if stuck:
        return False, "; ".join(stuck[:4])
    return True, "no session is stuck"


register("cluster_nodes", _nodes)
register("model_backend", _model)
register("sessions_stuck", _stuck)
