import pytest

from turnstone_gateway.events import Action, Event
from turnstone_gateway.state import State


def test_event_defaults_and_validation():
    e = Event(type="job_finished", text="done")
    assert e.severity == "info" and len(e.id) == 32 and e.ts > 0 and e.actions == ()
    assert Event(type="job_finished", text="x").id != e.id
    assert e.with_text("short").text == "short" and e.with_text("short").id == e.id
    with pytest.raises(ValueError):
        Event(type="", text="x")
    with pytest.raises(ValueError):
        Event(type="t", text="x", severity="loud")
    a = Action(id="approve", label="Approve", style="positive")
    assert Event(type="approval_required", text="x", actions=(a,)).actions[0].label == "Approve"


def test_deliveries_survive_a_restart(tmp_path):
    path = str(tmp_path / "sub" / "gw.sqlite")
    s = State(path)
    s.save_delivery("approval_required", "ws1:c1", "discord", "msg-1", "e1")
    s.save_delivery("approval_required", "ws1:c1", "console", "e1", "e1")
    s.save_delivery("approval_required", "ws1:c1", "discord", "msg-2", "e2")   # same message, new ref
    s.close()
    s = State(path)
    assert s.deliveries("approval_required", "ws1:c1") == {"discord": "msg-2", "console": "e1"}
    assert s.deliveries("approval_required", "other") == {}
    s.forget_deliveries("approval_required", "ws1:c1")
    assert s.deliveries("approval_required", "ws1:c1") == {}


def test_kv_and_audit_and_ping():
    s = State(":memory:")
    assert s.kv_get("x") is None and s.kv_get("x", "d") == "d"
    s.kv_set("x", "1"); s.kv_set("x", "2")
    assert s.kv_get("x") == "2"
    for i in range(3):
        s.audit("alex", "approve", f"ws{i}", "always=false")
    tail = s.audit_tail(2)
    assert [r["target"] for r in tail] == ["ws1", "ws2"] and tail[0]["actor"] == "alex"
    assert s.ping() is True


def test_an_unusable_database_path_gives_a_clear_message_not_a_traceback(tmp_path):
    import pytest

    from turnstone_gateway.state import StateError

    blocked = tmp_path / "blocked"
    blocked.write_text("I am a file, not a folder", encoding="utf-8")
    with pytest.raises(StateError) as err:
        State(str(blocked / "gateway.sqlite"))
    message = str(err.value)
    assert "cannot open the gateway's database" in message and "may write to it" in message
