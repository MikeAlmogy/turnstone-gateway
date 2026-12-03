"""Stage 3: the Turnstone read side, against a fake REST client and fed stream lines. No network."""
import asyncio
import json
from pathlib import Path

from turnstone_gateway import channels
from turnstone_gateway.config import parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.health import HealthState
from turnstone_gateway.state import State
from turnstone_gateway.turnstone import TurnstoneSource, approval_event, judge_summary
from turnstone_gateway.vendor.turnstone_mcp.client import TurnstoneError

FIXTURE = Path(__file__).parent / "fixtures" / "pending_cluster_detail.json"
WS, CHILD = "a" * 32, "b" * 32


class FakeClient:
    def __init__(self):
        self.details, self.attention, self.calls, self.fail = {}, [], [], None

    def whoami(self):
        return {"user_id": "u1", "username": "Alex"}

    def cluster_workstreams(self, state=None, **_):
        if self.fail:
            raise self.fail
        return {"workstreams": [{"id": i} for i in self.attention]}

    def ws_detail(self, ws_id, message_limit=20):
        self.calls.append(ws_id)
        if ws_id not in self.details:
            raise TurnstoneError("Session not found.", status=404)
        return self.details[ws_id]


def cycle(cid="c1", rec="review", risk="medium", judge_pending=False, func="bash"):
    verdict = {"recommendation": rec, "risk_level": risk, "intent_summary": "Deletes build output"} if rec else None
    return {"cycle_id": cid, "call_id": "call-" + cid, "judge_pending": judge_pending,
            "items": [{"call_id": "call-" + cid, "func_name": func, "header": f"{func}: rm -rf build",
                       "preview": "rm -rf build", "approval_label": func, "needs_approval": True, "error": None,
                       "heuristic_verdict": verdict, "judge_verdict": None}]}


def detail(cycles, owner="u1", kind="coordinator", name="Docs Index Setup"):
    return {"persisted": {"ws_id": WS, "kind": kind, "name": name, "user_id": owner},
            "live": {"state": "attention" if cycles else "running", "pending_approval": bool(cycles),
                     "pending_approval_details": cycles}, "messages": []}


def setup(extra_notifications=None, state=None):
    notes = {n: {"enabled": True} for n in ("approval_required", "approval_handled", "job_finished", "job_failed")}
    notes.update(extra_notifications or {})
    cfg = parse_config({"turnstone": {"url": "http://x", "debounce_seconds": 0, "poll_seconds": 1},
                        "channels": {"console": {"enabled": True}}, "notifications": notes})
    built = channels.build(cfg.channels)
    core = Core(cfg, state or State(":memory:"), built)
    client, health = FakeClient(), HealthState()
    return TurnstoneSource(cfg, core, health, client), core, built["console/default"], client, health


def run(scenario):
    async def wrapped():
        src, core, console, client, health = scenario["env"]
        await core.start()
        await src._whoami()
        try:
            await scenario["body"](src, core, console, client, health)
            await src.wait_checks()
            await core.drain()
        finally:
            await core.stop()
    asyncio.run(wrapped())


def state_event(ws=WS, state="attention", parent="", content="", kind="coordinator"):
    return {"type": "cluster_state", "ws_id": ws, "state": state, "kind": kind, "parent_ws_id": parent,
            "content": content, "node_id": "console", "activity_state": ""}


def test_attention_blip_of_an_auto_approved_tool_sends_nothing():
    env = setup()

    async def body(src, core, console, client, health):
        client.details[WS] = detail([])                     # by the time we look, nothing is pending
        src.on_event(state_event())
        src.on_event(state_event(state="running"))

    run({"env": env, "body": body})
    assert env[2].sent == [] and env[3].calls == [WS] and env[0].pending == {}


def test_a_real_wait_is_announced_once_then_marked_handled():
    env = setup()

    async def body(src, core, console, client, health):
        client.details[WS] = detail([cycle()])
        src.on_event(state_event())
        await src.wait_checks(); await core.drain()
        client.attention = [WS]
        await src.poll_once(); await src.wait_checks(); await core.drain()      # seen again: no second message
        assert len(console.sent) == 1 and list(src.pending) == [f"{WS}:c1"]
        client.details[WS] = detail([]); client.attention = []                 # approved in the browser
        await src.poll_once()

    run({"env": env, "body": body})
    src, _, console = env[0], env[1], env[2]
    event = console.sent[0]
    assert event.type == "approval_required" and event.key == f"{WS}:c1" and event.severity == "warning"
    assert event.title == "Approval needed: Docs Index Setup"
    assert "bash: rm -rf build" in event.text and "Judge: review, medium risk" in event.text
    assert [a.id for a in event.actions] == ["approve", "deny", "always"] and event.actions[0].confirm == ""
    assert event.data["can_always"] is True and event.data["cycle_id"] == "c1"
    assert [(ref, e.type) for ref, e in console.updated] == [(event.id, "approval_handled")]
    assert src.pending == {} and src.core.state.deliveries("approval_required", event.key) == {}


def test_session_of_another_user_gets_no_always_button():
    env = setup()

    async def body(src, core, console, client, health):
        client.details[WS] = detail([cycle()], owner="someone-else")
        await src.check(WS)

    run({"env": env, "body": body})
    event = env[2].sent[0]
    assert [a.id for a in event.actions] == ["approve", "deny"] and "another user" in event.text


def test_judge_deny_keeps_the_buttons_but_asks_for_confirmation():
    env = setup()

    async def body(src, core, console, client, health):
        client.details[WS] = detail([cycle(rec="deny", risk="high")])
        await src.check(WS)

    run({"env": env, "body": body})
    event = env[2].sent[0]
    assert "Judge: deny, high risk" in event.text and event.data["judge_deny"] is True
    assert [a.id for a in event.actions] == ["approve", "deny", "always"]
    assert "DENY" in event.actions[0].confirm and "DENY" in event.actions[2].confirm and event.actions[1].confirm == ""


def test_judge_line_variants():
    assert judge_summary(cycle(rec="", judge_pending=True)) == ("Judge: still deciding", False)
    assert judge_summary(cycle(rec="")) == ("Judge: no verdict", False)
    assert judge_summary(cycle(rec="review", judge_pending=True)) == ("Judge: review, medium risk (preliminary)", False)
    assert judge_summary(cycle(rec="approve", risk="low")) == ("Judge: approve, low risk", False)


def test_real_recorded_pending_approval_from_turnstone():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    ws = data["persisted"]["ws_id"]
    cyc = data["live"]["pending_approval_details"][0]
    event = approval_event(ws, {"name": "Docs Index Setup", "kind": "coordinator"}, cyc, True)
    assert "send_to_workstream" in event.text and "Judge: review" in event.text
    assert event.key == f"{ws}:{cyc['cycle_id']}" and len(event.text) < 600 and "?" not in event.text


def test_session_that_disappeared_closes_its_message():
    env = setup()

    async def body(src, core, console, client, health):
        client.details[WS] = detail([cycle()])
        await src.check(WS); await core.drain()
        del client.details[WS]                               # 404 from now on
        await src.poll_once()

    run({"env": env, "body": body})
    assert len(env[2].updated) == 1 and "no longer exists" in env[2].updated[0][1].text and env[0].pending == {}


def test_job_finished_for_top_level_sessions_only_and_failures_for_all():
    env = setup()

    async def body(src, core, console, client, health):
        src.on_event({"type": "ws_created", "ws_id": WS, "name": "Docs Index Setup", "kind": "coordinator", "user_id": "u1"})
        src.on_event({"type": "ws_created", "ws_id": CHILD, "name": "worker", "kind": "interactive", "parent_ws_id": WS, "user_id": "u1"})
        for ws, parent in ((CHILD, WS), (WS, "")):
            src.on_event(state_event(ws, "thinking", parent))
            src.on_event(state_event(ws, "idle", parent, content="All  chapters\nare done."))
        src.on_event(state_event(WS, "idle"))                # idle -> idle: not a new completion
        src.on_event(state_event(CHILD, "thinking", WS))
        src.on_event(state_event(CHILD, "error", WS, content="model backend unreachable"))

    run({"env": env, "body": body})
    got = [(e.type, e.title, e.text) for e in env[2].sent]
    assert got == [("job_finished", "Finished: Docs Index Setup", "All chapters are done."),
                   ("job_failed", "Error: worker", "model backend unreachable")]


def test_children_can_be_included_and_rename_is_followed():
    env = setup({"job_finished": {"enabled": True, "include_children": True}})

    async def body(src, core, console, client, health):
        src.on_event({"type": "ws_created", "ws_id": CHILD, "name": "ws-1234", "kind": "interactive", "parent_ws_id": WS})
        src.on_event({"type": "ws_rename", "ws_id": CHILD, "name": "Chapter QA"})
        src.on_event(state_event(CHILD, "running", WS)); src.on_event(state_event(CHILD, "idle", WS, content="ok"))
        src.on_event({"type": "ws_closed", "ws_id": CHILD})

    run({"env": env, "body": body})
    assert [e.title for e in env[2].sent] == ["Finished: Chapter QA"] and CHILD not in env[0].sessions


def test_snapshot_resyncs_and_checks_sessions_already_waiting():
    env = setup()

    async def body(src, core, console, client, health):
        client.details[WS] = detail([cycle()])
        src.sessions["stale"] = {"name": "old"}
        src.on_line("data: " + json.dumps({"type": "snapshot", "nodes": [{"node_id": "console", "workstreams": [
            {"id": WS, "name": "Docs Index Setup", "kind": "coordinator", "state": "attention", "user_id": "u1"}]}]}))
        src.on_line(": ping - 2026-11-15"); src.on_line("data: {not json"); src.on_line("")

    run({"env": env, "body": body})
    assert "stale" not in env[0].sessions and len(env[2].sent) == 1


def test_dropped_stream_reconnects_and_health_follows():
    env = setup()
    src, health = env[0], env[4]
    attempts, seen = [], []

    def factory():
        attempts.append(1)

        async def lines():
            if len(attempts) == 1:
                yield ": ping"
                seen.append(health.snapshot()["checks"]["event_stream"]["ok"])
                raise ConnectionError("connection reset")
            if len(attempts) == 2:
                seen.append(health.snapshot()["checks"]["event_stream"]["ok"])
                yield "data: " + json.dumps(state_event(WS, "thinking"))
                yield "data: " + json.dumps(state_event(WS, "idle", content="done"))
                seen.append(health.snapshot()["checks"]["event_stream"]["ok"])
            await asyncio.sleep(3600)
            yield ""
        return lines()

    async def body(src, core, console, client, health):
        src._lines, src.backoff_start = factory, 0.01
        task = asyncio.create_task(src._stream_loop())
        for _ in range(200):
            if len(attempts) >= 3 or len(seen) >= 3:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    run({"env": env, "body": body})
    assert seen == [True, False, True] and len(attempts) >= 2
    assert [e.type for e in env[2].sent] == ["job_finished"]


def test_errors_are_reported_to_health_not_raised():
    env = setup()

    async def body(src, core, console, client, health):
        client.fail = TurnstoneError("Turnstone not reachable", status=None)
        await src.poll_once()
        first = health.snapshot()["checks"]["turnstone_console"]["ok"]
        client.fail = TurnstoneError("Token missing or invalid", status=401)
        await src.poll_once()
        checks = health.snapshot()["checks"]
        assert first is False and checks["token_valid"]["ok"] is False and checks["turnstone_console"]["ok"] is True
        client.fail = None
        await src.poll_once()

    run({"env": env, "body": body})
    assert env[4].snapshot()["checks"]["turnstone_console"]["ok"] is True


def test_pending_approvals_survive_a_gateway_restart(tmp_path):
    path = str(tmp_path / "gw.sqlite")
    env = setup(state=State(path))

    async def body(src, core, console, client, health):
        client.details[WS] = detail([cycle()])
        await src.check(WS)

    run({"env": env, "body": body})
    env[1].state.close()
    env2 = setup(state=State(path))
    assert list(env2[0].pending) == [f"{WS}:c1"]

    async def body2(src, core, console, client, health):
        client.details[WS] = detail([cycle()]); client.attention = [WS]
        await src.poll_once(); await src.wait_checks(); await core.drain()
        assert console.sent == []                            # still waiting: not announced a second time
        client.details[WS] = detail([]); client.attention = []
        await src.poll_once()

    run({"env": env2, "body": body2})
    assert env2[0].pending == {}
