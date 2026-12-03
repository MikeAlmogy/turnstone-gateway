"""Stage 2 acceptance: every event type reaches the console channel; a new channel and a new
notification type plug in without core changes; disabled entries receive nothing."""
import asyncio
from pathlib import Path

import pytest

from turnstone_gateway import channels, notifications
from turnstone_gateway.config import ConfigError, load_config, parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.events import Event
from turnstone_gateway.state import State

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "config.example.yaml"


class FakeChannel:
    """A second channel, defined only here in the tests."""

    def __init__(self, entry):
        self.name = entry.name
        self.fail = bool(entry.settings.get("fail"))
        self.sent, self.updated, self.started, self.stopped = [], [], False, False

    async def start(self, core):
        self.started = True

    async def stop(self):
        self.stopped = True

    async def send(self, event):
        if self.fail:
            raise RuntimeError("channel is down")
        self.sent.append(event)
        return f"{self.name}-{len(self.sent)}"

    async def update(self, ref, event):
        self.updated.append((ref, event))


@pytest.fixture(autouse=True)
def _clean_registries():
    channels.discover(); notifications.discover()   # built-ins register once, at import
    before_c, before_n = dict(channels._FACTORIES), dict(notifications._PREPARERS)
    yield
    channels._FACTORIES.clear(); channels._FACTORIES.update(before_c)
    notifications._PREPARERS.clear(); notifications._PREPARERS.update(before_n)


def make(raw_extra=None, cfg=None):
    if cfg is None:
        raw = {"turnstone": {"url": "http://x"}, "channels": {"console": {"enabled": True}},
               "notifications": {"job_finished": {"enabled": True}}}
        for section, body in (raw_extra or {}).items():
            raw.setdefault(section, {}).update(body)
        cfg = parse_config(raw)
    built = channels.build(cfg.channels)
    return Core(cfg, State(":memory:"), built), built


def run(coro):
    return asyncio.run(coro)


def test_every_enabled_type_of_the_example_config_reaches_the_console():
    cfg = load_config(EXAMPLE)
    core, built = make(cfg=cfg)

    async def go():
        await core.start()
        for name in cfg.notifications:
            core.emit(Event(type=name, text=f"text for {name}", source="test"))
        await core.drain()
        await core.stop()

    run(go())
    got = [e.type for e in built["console/default"].sent]
    enabled = [e.name for e in cfg.enabled("notifications")]
    assert got == enabled and len(enabled) == 14
    assert not {"model_slow", "resource_warning", "daily_summary"} & set(got)


def test_a_new_channel_plugs_in_without_core_changes():
    channels.register("fake", FakeChannel)
    core, built = make({"channels": {"fake": {"enabled": True}}})

    async def go():
        await core.start()
        refs = await core.publish(Event(type="job_finished", text="done"))
        await core.stop()
        return refs

    refs = run(go())
    assert set(refs) == {"console/default", "fake/default"} and refs["fake/default"] == "fake-1"
    assert built["fake/default"].started and built["fake/default"].stopped and len(built["fake/default"].sent) == 1


def test_disabled_channel_and_disabled_or_unknown_type_receive_nothing():
    channels.register("fake", FakeChannel)
    core, built = make({"channels": {"fake": {"enabled": False}},
                        "notifications": {"daily_summary": {"enabled": False}}})
    assert "fake" not in built

    async def go():
        a = await core.publish(Event(type="daily_summary", text="x"))
        b = await core.publish(Event(type="not_in_config", text="x"))
        return a, b

    assert run(go()) == ({}, {}) and built["console/default"].sent == []


def test_enabled_channel_without_a_module_is_a_config_error():
    cfg = parse_config({"turnstone": {"url": "http://x"}, "channels": {"pager": {"enabled": True}}})
    with pytest.raises(ConfigError, match="pager"):
        channels.build(cfg.channels)


def test_a_new_notification_type_plugs_in_without_core_changes():
    def shout(event, settings):
        if settings.get("drop"):
            return None
        return event.with_text(event.text.upper() + settings.get("suffix", ""))

    notifications.register("brand_new", shout)
    core, built = make({"notifications": {"brand_new": {"enabled": True, "suffix": "!"},
                                          "silenced": {"enabled": True, "drop": True}}})
    notifications.register("silenced", shout)

    async def go():
        await core.publish(Event(type="brand_new", text="hello"))
        await core.publish(Event(type="silenced", text="hello"))

    run(go())
    assert [e.text for e in built["console/default"].sent] == ["HELLO!"]


def test_text_is_clipped_to_max_chars():
    core, built = make({"notifications": {"job_finished": {"enabled": True, "max_chars": 20}}})
    run(core.publish(Event(type="job_finished", text="x" * 500)))
    text = built["console/default"].sent[0].text
    assert len(text) == 20 and text.endswith("...")


def test_same_key_edits_instead_of_sending_again_and_update_edits_another_type():
    channels.register("fake", FakeChannel)
    core, built = make({"channels": {"fake": {"enabled": True}},
                        "notifications": {"approval_required": {"enabled": True},
                                          "approval_handled": {"enabled": True}}})

    async def go():
        first = await core.publish(Event(type="approval_required", text="approve bash?", key="ws1:c1"))
        again = await core.publish(Event(type="approval_required", text="approve bash? (reminder)", key="ws1:c1"))
        handled = await core.update("approval_required", "ws1:c1",
                                    Event(type="approval_handled", text="handled in the browser"))
        nothing = await core.update("approval_required", "unknown-key",
                                    Event(type="approval_handled", text="x"))
        return first, again, handled, nothing

    first, again, handled, nothing = run(go())
    fake = built["fake/default"]
    assert len(fake.sent) == 1 and first == again == handled and nothing == {}
    assert [ref for ref, _ in fake.updated] == ["fake-1", "fake-1"]
    assert fake.updated[-1][1].text == "handled in the browser"


def test_one_failing_channel_does_not_block_the_others():
    channels.register("fake", FakeChannel)
    core, built = make({"channels": {"fake": {"enabled": True, "fail": True}}})
    refs = run(core.publish(Event(type="job_finished", text="done", key="k")))
    assert set(refs) == {"console/default"} and len(built["console/default"].sent) == 1


def test_notification_can_be_limited_to_named_channels():
    channels.register("fake", FakeChannel)
    core, built = make({"channels": {"fake": {"enabled": True}},
                        "notifications": {"job_finished": {"enabled": True, "channels": ["fake"]}}})
    refs = run(core.publish(Event(type="job_finished", text="done")))
    assert set(refs) == {"fake/default"} and built["console/default"].sent == []


def test_a_channel_that_fails_to_start_is_switched_off():
    class Broken(FakeChannel):
        async def start(self, core):
            raise RuntimeError("no connection")

    channels.register("fake", Broken)
    core, built = make({"channels": {"fake": {"enabled": True}}})

    async def go():
        await core.start()
        refs = await core.publish(Event(type="job_finished", text="done"))
        await core.stop()
        return refs

    assert set(run(go())) == {"console/default"}


def test_console_is_a_known_channel():
    assert "console" in channels.known()
