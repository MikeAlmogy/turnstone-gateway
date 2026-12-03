"""Stage 7: alerts when something stays broken, and a message when it comes back."""
import asyncio
import time

from turnstone_gateway import channels
from turnstone_gateway.config import parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.health import HealthState
from turnstone_gateway.state import State
from turnstone_gateway.watchdog import Watchdog, _model, _nodes, _stuck, known_probes

CHECKS = {"turnstone_console": {"enabled": True, "interval_seconds": 30, "failures": 3, "repeat_minutes": 30},
          "model_backend": {"enabled": True, "interval_seconds": 30, "failures": 2, "repeat_minutes": 10},
          "event_stream": {"enabled": True, "interval_seconds": 30, "failures": 2},
          "sessions_stuck": {"enabled": True, "interval_seconds": 60, "after_minutes": 30},
          "host_resources": {"enabled": False, "interval_seconds": 30}}
NOTES = {n: {"enabled": True} for n in ("turnstone_down", "model_down", "stream_lost", "session_stuck",
                                        "gateway_problem", "job_finished")}


class FakeSource:
    def __init__(self):
        self.sessions = {}
        self.nodes = {"nodes": [
            {"node_id": "node-1", "reachable": True, "health": {"model": "Qwen", "backend": {"status": "ok"}}},
            {"node_id": "node-2", "reachable": True, "health": {"model": "Qwen", "backend": {"status": "ok"}}}]}

    async def _call(self, method, *a, **k):
        if method == "cluster_nodes":
            return self.nodes
        raise AssertionError(method)


def setup(checks=None, notes=None, state=None):
    cfg = parse_config({"turnstone": {"url": "http://x"}, "channels": {"console": {"enabled": True}},
                        "checks": checks or CHECKS, "notifications": notes or NOTES})
    built = channels.build(cfg.channels)
    core = Core(cfg, state or State(":memory:"), built)
    health, source = HealthState(), FakeSource()
    return Watchdog(cfg, core.state, health, core, source), core, health, built["console/default"], source


def run(core, body):
    async def go():
        await core.start()
        try:
            await body()
            await core.drain()
        finally:
            await core.stop()
    asyncio.run(go())


def age(health, name, seconds):
    """Pretend the check has been in its current state this long."""
    health._checks[name]["since"] -= seconds


def test_a_blip_says_nothing_but_a_real_outage_alerts_once_then_repeats():
    wd, core, health, console, _ = setup()

    async def body():
        health.report("turnstone_console", False, "connection refused")
        await wd.look()                                     # 3 * 30s has not passed yet
        await core.drain()
        assert console.sent == []
        age(health, "turnstone_console", 95)
        await wd.look()
        await wd.look()                                     # the repeat time has not passed
        await core.drain()
        assert len(console.sent) == 1
        wd._save_alert_state("turnstone_console", {"alerted_at": time.time() - 31 * 60, "since": 0})
        await wd.look()

    run(core, body)
    first, again = console.sent[0], console.sent[1]
    assert first.type == "turnstone_down" and first.severity == "critical"
    assert first.title == "Problem: Turnstone" and "connection refused" in first.text
    assert "has been failing for about 2 minutes" in first.text and "Agents may be stopped" in first.text
    assert again.title == "Still failing: Turnstone"


def test_recovery_is_reported_and_the_alert_state_is_cleared():
    wd, core, health, console, _ = setup()

    async def body():
        health.report("turnstone_console", False, "down")
        age(health, "turnstone_console", 200)
        await wd.look()
        health.report("turnstone_console", True, "answers")
        await wd.look()
        await wd.look()                                     # no second recovery message
        await core.drain()

    run(core, body)
    assert [e.title for e in console.sent] == ["Problem: Turnstone", "Back: Turnstone"]
    back = console.sent[1]
    assert back.severity == "info" and "working again, after about 3 minutes" in back.text   # the outage lasted 200s
    assert wd._alert_state("turnstone_console") == {}


def test_a_check_that_recovers_before_the_threshold_never_alerts():
    wd, core, health, console, _ = setup()

    async def body():
        health.report("turnstone_console", False, "blip")
        age(health, "turnstone_console", 60)                # under 3 * 30
        await wd.look()
        health.report("turnstone_console", True, "answers")
        await wd.look()
        await core.drain()

    run(core, body)
    assert console.sent == []


def test_each_check_maps_to_its_own_notification_and_disabled_ones_are_ignored():
    wd, core, health, console, _ = setup()

    async def body():
        for name in ("model_backend", "event_stream", "host_resources"):
            health.report(name, False, "x")
            age(health, name, 300)
        await wd.look()
        await core.drain()

    run(core, body)
    assert [(e.type, e.title) for e in console.sent] == [
        ("model_down", "Problem: The AI model"),
        ("stream_lost", "Problem: The connection to Turnstone's event stream")]


def test_a_notification_type_that_is_switched_off_silences_its_alerts():
    notes = dict(NOTES)
    notes["turnstone_down"] = {"enabled": False}
    wd, core, health, console, _ = setup(notes=notes)

    async def body():
        health.report("turnstone_console", False, "down")
        age(health, "turnstone_console", 300)
        await wd.look()
        await core.drain()

    run(core, body)
    assert console.sent == []


def test_an_outage_across_a_restart_is_not_announced_twice():
    state = State(":memory:")
    wd, core, health, console, _ = setup(state=state)

    async def body():
        health.report("turnstone_console", False, "down")
        age(health, "turnstone_console", 300)
        await wd.look()
        await core.drain()

    run(core, body)
    assert len(console.sent) == 1
    wd2, core2, health2, console2, _ = setup(state=state)        # same database: as if restarted

    async def body2():
        health2.report("turnstone_console", False, "still down")
        age(health2, "turnstone_console", 400)
        await wd2.look()
        await core2.drain()

    run(core2, body2)
    assert console2.sent == []                                   # the stored alert state knows it was said


def test_probe_nodes_and_model():
    wd, core, health, console, source = setup()
    entry = core.cfg.checks["model_backend"]
    assert asyncio.run(_nodes(wd, entry)) == (True, "2 nodes up")
    assert asyncio.run(_model(wd, entry))[0] is True
    source.nodes["nodes"][1]["reachable"] = False
    source.nodes["nodes"][1]["reachable_reason"] = "timeout"
    ok, detail = asyncio.run(_nodes(wd, entry))
    assert ok is False and "1/2 nodes unreachable: node-2" in detail and "timeout" in detail
    source.nodes["nodes"][0]["health"]["backend"]["status"] = "error"
    ok, detail = asyncio.run(_model(wd, entry))
    assert ok is False and "node-1: error" in detail
    source.nodes = {"nodes": []}
    assert asyncio.run(_nodes(wd, entry)) == (False, "Turnstone reports no nodes at all")
    assert asyncio.run(_model(wd, entry))[0] is False


def test_probe_stuck_sessions():
    wd, core, health, console, source = setup()
    entry = core.cfg.checks["sessions_stuck"]
    now = time.time()
    source.sessions = {"a" * 32: {"name": "Chapter Audit", "state": "thinking", "changed": now - 45 * 60},
                       "b" * 32: {"name": "Quick one", "state": "thinking", "changed": now - 60},
                       "c" * 32: {"name": "Idle one", "state": "idle", "changed": now - 10 * 3600}}
    ok, detail = asyncio.run(_stuck(wd, entry))
    assert ok is False and "Chapter Audit (45 min)" in detail
    assert "Quick one" not in detail and "Idle one" not in detail
    source.sessions = {}
    assert asyncio.run(_stuck(wd, entry)) == (True, "no session is stuck")


def test_a_failing_probe_is_reported_not_crashed():
    wd, core, health, console, source = setup()

    async def boom(watchdog, entry):
        raise RuntimeError("node list exploded")

    async def body():
        task = asyncio.create_task(wd._probe_loop(core.cfg.checks["model_backend"], boom))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    run(core, body)
    report = health.snapshot()["checks"]["model_backend"]
    assert report["ok"] is False and "RuntimeError: node list exploded" in report["detail"]


def test_the_built_in_probes_are_registered():
    assert known_probes() == ["cluster_nodes", "model_backend", "sessions_stuck"]


def test_one_outage_gives_one_message_not_one_per_check():
    wd, core, health, console, _ = setup()

    async def body():
        for name in ("turnstone_console", "model_backend", "event_stream"):
            health.report(name, False, "connection refused")
            age(health, name, 300)
        await wd.look()
        await core.drain()
        assert [e.title for e in console.sent] == ["Problem: Turnstone"]     # not three messages
        for name in ("turnstone_console", "model_backend", "event_stream"):  # everything comes back
            health.report(name, True, "fine")
        await wd.look()
        await core.drain()
        assert [e.title for e in console.sent][-1] == "Back: Turnstone"
        assert len(console.sent) == 2                                        # and one recovery, not three

    run(core, body)


def test_a_check_still_alerts_on_its_own_when_turnstone_is_fine():
    wd, core, health, console, _ = setup()

    async def body():
        health.report("turnstone_console", True, "answers")
        health.report("model_backend", False, "node-1: error")
        age(health, "model_backend", 300)
        await wd.look()
        await core.drain()

    run(core, body)
    assert [e.title for e in console.sent] == ["Problem: The AI model"]


def test_a_dependent_check_alerts_once_the_cause_is_fixed_but_it_is_still_broken():
    wd, core, health, console, _ = setup()

    async def body():
        health.report("turnstone_console", False, "down")
        health.report("model_backend", False, "node-1: error")
        for name in ("turnstone_console", "model_backend"):
            age(health, name, 300)
        await wd.look()
        health.report("turnstone_console", True, "answers")                  # Turnstone is back
        await wd.look()                                                      # the model is still broken
        await core.drain()

    run(core, body)
    assert [e.title for e in console.sent] == ["Problem: Turnstone", "Back: Turnstone", "Problem: The AI model"]
