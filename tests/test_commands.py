"""Commands against a fake Turnstone client. No network."""
import asyncio

import pytest

from turnstone_gateway.commands import Commands, parse_text_command
from turnstone_gateway.config import parse_config
from turnstone_gateway.health import HealthState
from turnstone_gateway.state import State
from turnstone_gateway.vendor.turnstone_mcp.client import TurnstoneError

PERSONAS = {"personas": [
    {"name": "engineer", "display_name": "Engineer", "is_default": True, "applies_to_kinds": ["interactive"]},
    {"name": "researcher", "display_name": "Researcher ", "is_default": False, "applies_to_kinds": ["interactive"]},
    {"name": "orchestrator", "display_name": "Manager / Orchestrator", "is_default": True, "applies_to_kinds": ["coordinator"]},
    {"name": "executive", "display_name": "Executive", "is_default": False, "applies_to_kinds": ["coordinator"]}]}
MODELS = {"models": [{"alias": "Qwen2.5Local"}, {"alias": "Qwen3.8Local"}], "default_alias": "Qwen3.8Local"}
ROWS = [{"id": "a" * 32, "name": "Docs Index Setup", "kind": "coordinator", "state": "idle"},
        {"id": "b" * 32, "name": "Docs Index Chapter", "kind": "interactive", "state": "thinking"},
        {"id": "c" * 32, "name": "Old one", "kind": "interactive", "state": "closed"}]


class FakeClient:
    def __init__(self):
        self.created, self.sent, self.fail = [], [], None

    def personas(self): return PERSONAS
    def models(self): return MODELS
    def cluster_workstreams(self, **_): return {"workstreams": ROWS}

    def cluster_snapshot(self):
        node = lambda i, ok=True: {"node_id": i, "reachable": ok, "health": {"model": "Qwen3.8FlashQ4", "backend": {"status": "ok"}}}
        return {"nodes": [node("node-1"), node("node-2", False), {"node_id": "console", "reachable": True, "health": {}}],
                "overview": {"states": {"running": 0, "thinking": 1, "attention": 0, "idle": 1, "error": 0}}}

    def new_session(self, name, initial_message="", persona="", model=""):
        if self.fail: raise self.fail
        self.created.append(("interactive", name, persona, model, initial_message))
        return {"status": "ok", "correlation_id": "d" * 32, "target_node": "node-1"}

    def send(self, ws_id, message, client_send_id=None, *, routed=False):
        self.sent.append((ws_id, message, routed))
        return {"status": "ok", "msg_id": "m1"}


class Source:
    pending = {"x:y": 1.0}


def make():
    cfg = parse_config({"turnstone": {"url": "http://x"}})
    client, state, health = FakeClient(), State(":memory:"), HealthState()
    health.report("turnstone_console", True)
    cmds = Commands(cfg, state, health, client, Source(), token="t")

    async def fake_coordinator(name, persona, text):
        client.created.append(("coordinator", name, persona, "", text))
        return "e" * 32
    cmds._create_coordinator = fake_coordinator
    return cmds, client, state


def run(cmds, name, args=None, channel="discord"):
    return asyncio.run(cmds.run(channel, "508", name, args or {}))


def test_new_defaults_to_an_interactive_engineer():
    cmds, client, state = make()
    reply = run(cmds, "new", {"text": "Fix the failing build"})
    assert client.created == [("interactive", "Fix the failing build", "engineer", "", "Fix the failing build")]
    assert "Started" in reply and "interactive, agent type engineer" in reply and "id dddddddd" in reply
    assert state.audit_tail()[-1]["action"] == "command:new" and state.audit_tail()[-1]["actor"] == "discord:508"
    assert "Fix the failing" not in state.audit_tail()[-1]["detail"]          # the task text is not copied into the audit log


def test_new_coordinator_and_agent_type_decides_the_kind():
    cmds, client, _ = make()
    run(cmds, "new", {"kind": "coordinator", "text": "Plan chapter 5"})
    run(cmds, "new", {"persona": "executive", "text": "Decide the roadmap"})
    run(cmds, "new", {"persona": "Researcher", "model": "qwen2.5local", "text": "Find papers", "name": "Paper hunt"})
    assert client.created == [("coordinator", "Plan chapter 5", "orchestrator", "", "Plan chapter 5"),
                              ("coordinator", "Decide the roadmap", "executive", "", "Decide the roadmap"),
                              ("interactive", "Paper hunt", "researcher", "Qwen2.5Local", "Find papers")]


def test_new_refuses_bad_combinations_without_creating_anything():
    cmds, client, _ = make()
    assert "Give the task text" in run(cmds, "new", {"text": "  "})
    assert "Unknown agent type 'wizard'" in run(cmds, "new", {"persona": "wizard", "text": "x"})
    assert "not for coordinator" in run(cmds, "new", {"kind": "coordinator", "persona": "engineer", "text": "x"})
    assert "Unknown model" in run(cmds, "new", {"model": "gpt", "text": "x"})
    assert "Unknown kind" in run(cmds, "new", {"kind": "swarm", "text": "x"})
    assert client.created == []
    assert "model choice was ignored" in run(cmds, "new", {"kind": "coordinator", "model": "Qwen3.8Local", "text": "x"})


def test_send_finds_the_session_by_name_or_id_and_uses_the_right_family():
    cmds, client, _ = make()
    assert "Sent to \"Docs Index Setup\"" in run(cmds, "send", {"session": "docs index setup", "text": "continue"})
    assert "Sent to" in run(cmds, "send", {"session": "bbbbbb", "text": "status?"})
    assert client.sent == [("a" * 32, "continue", False), ("b" * 32, "status?", True)]
    assert "matches 2 sessions" in run(cmds, "send", {"session": "docs", "text": "x"})
    assert "No running session matches 'old one'" in run(cmds, "send", {"session": "old one", "text": "x"})   # closed ones are not offered
    assert "Give the message" in run(cmds, "send", {"session": "docs index setup", "text": ""})
    assert "Say which session" in run(cmds, "send", {"session": "", "text": "x"})
    assert len(client.sent) == 2


def test_status_sessions_help_and_unknown():
    cmds, _, _ = make()
    status = run(cmds, "status")
    assert "Turnstone: 1/2 nodes up" in status and "Model: Qwen3.8FlashQ4" in status and "1 thinking, 1 idle" in status
    assert "Waiting for your approval: 1" in status and "Gateway: ok" in status
    assert "interactive: engineer (default)" in status and "Qwen3.8Local (default)" in status
    sessions = run(cmds, "sessions")
    assert "Docs Index Setup | coordinator, idle | id aaaaaaaa" in sessions and "Old one" not in sessions
    assert "/new engineer Fix the failing build" in run(cmds, "help", channel="telegram")
    assert "`/new`" in run(cmds, "help", channel="discord")
    assert "Unknown command 'reboot'" in run(cmds, "reboot")


def test_turnstone_errors_become_a_readable_reply():
    cmds, client, _ = make()
    client.fail = TurnstoneError("Turnstone not reachable at http://x (timeout)")
    reply = run(cmds, "new", {"text": "x"})
    assert reply.startswith("Turnstone refused or is not reachable") and "Traceback" not in reply


@pytest.mark.parametrize("text, expected", [
    ("/status", ("status", {})),
    ("/sessions@AlexTurnstoeBot", ("sessions", {})),
    ("/start", ("help", {})),
    ("/new Fix the build", ("new", {"text": "Fix the build"})),
    ("/new engineer Fix the build", ("new", {"persona": "engineer", "text": "Fix the build"})),
    ("/new coordinator Plan the next chapter", ("new", {"kind": "coordinator", "text": "Plan the next chapter"})),
    ("/new coordinator executive model=qwen2.5local Decide", ("new", {"kind": "coordinator", "persona": "executive", "model": "Qwen2.5Local", "text": "Decide"})),
    ("/new Engineer the engineer should fix it", ("new", {"persona": "engineer", "text": "the engineer should fix it"})),
    ("/send Docs Index: continue with chapter 4: now", ("send", {"session": "Docs Index", "text": "continue with chapter 4: now"})),
    ("/send no colon here", ("send", {"session": "", "text": ""})),
])
def test_telegram_text_parser(text, expected):
    got = parse_text_command(text, personas=("engineer", "researcher", "orchestrator", "executive"),
                             models=("Qwen2.5Local", "Qwen3.8Local"))
    assert got == expected
