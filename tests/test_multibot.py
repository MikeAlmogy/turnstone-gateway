"""v2.0 H.14 step 3: several bots on one channel, each addressed on its own."""
import asyncio

from turnstone_gateway import channels
from turnstone_gateway.channels.console import ConsoleChannel
from turnstone_gateway.config import Entry, parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.events import Event
from turnstone_gateway.mute import ALL, Mute
from turnstone_gateway.state import State

WS = "a" * 32
TYPES = ("job_finished", "job_failed", "mute_ended")


def cfg_with(channels_block, notifications=None):
    return parse_config({"turnstone": {"url": "http://x"},
                         "channels": channels_block,
                         "notifications": notifications
                         or {n: {"enabled": True} for n in TYPES}})


def core_with(addresses, notifications=None):
    """A Core whose bots are console channels, so what each one received can be read back."""
    cfg = cfg_with({"console": {"enabled": True}}, notifications)
    built = {at: ConsoleChannel(Entry(name=at, enabled=True, settings={})) for at in addresses}
    core = Core(cfg, State(":memory:"), built)
    core.mute = Mute(core.state, core)
    core.on_unmute = None
    return core, built


def run(core, body):
    async def go():
        await core.start()
        try:
            await body()
            await core.drain()
        finally:
            await core.stop()
    asyncio.run(go())


def test_build_makes_one_instance_per_bot_keyed_by_address():
    cfg = cfg_with({"console": {"enabled": True, "bots": [
        {"bot_id": "default", "keep": 5},
        {"bot_id": "second", "keep": 9},
    ]}})
    built = channels.build(cfg.channels)
    assert sorted(built) == ["console/default", "console/second"]
    assert built["console/default"].addr == "console/default"
    assert built["console/second"].addr == "console/second"
    assert built["console/default"]._keep == 5 and built["console/second"]._keep == 9
    assert built["console/default"] is not built["console/second"]


def test_the_same_person_in_two_bots_mutes_them_separately():
    """H.14: mute state is per bot, so silencing one of my bots does not silence the other."""
    core, built = core_with(["telegram/default", "telegram/adam"])

    async def body():
        core.mute.start("telegram/default", ALL, "", None, "telegram/default:644")
        await core.publish(Event(type="job_finished", text="x", source=WS))

    run(core, body)
    assert built["telegram/default"].sent == []
    assert [e.type for e in built["telegram/adam"].sent] == ["job_finished"]


def test_a_mute_on_one_bot_is_not_a_mute_on_the_other_even_for_the_same_session():
    core, built = core_with(["telegram/default", "telegram/adam"])

    async def body():
        core.mute.start("telegram/adam", WS, "Docs Index Setup", None, "telegram/adam:644")
        await core.publish(Event(type="job_failed", text="x", source=WS, data={"ws_id": WS}))

    run(core, body)
    assert built["telegram/adam"].sent == []
    assert [e.type for e in built["telegram/default"].sent] == ["job_failed"]


def test_a_notification_limited_to_a_channel_reaches_every_bot_on_it():
    core, built = core_with(["telegram/default", "telegram/adam", "discord/default"],
                            notifications={"job_finished": {"enabled": True, "channels": ["telegram"]}})

    async def body():
        await core.publish(Event(type="job_finished", text="x", source=WS))

    run(core, body)
    assert len(built["telegram/default"].sent) == 1
    assert len(built["telegram/adam"].sent) == 1
    assert built["discord/default"].sent == []


def test_a_notification_limited_to_one_bot_reaches_only_that_bot():
    core, built = core_with(["telegram/default", "telegram/adam", "discord/default"],
                            notifications={"job_finished": {"enabled": True,
                                                            "channels": ["telegram/adam"]}})

    async def body():
        await core.publish(Event(type="job_finished", text="x", source=WS))

    run(core, body)
    assert len(built["telegram/adam"].sent) == 1
    assert built["telegram/default"].sent == [] and built["discord/default"].sent == []


class RecordingIdentity:
    """Notes which channel it was asked about, to prove the bot is not passed to Turnstone."""

    def __init__(self):
        self.asked = []

    def who(self, channel, chat_id):
        self.asked.append(channel)
        return None

    def user_id(self, channel, chat_id):
        self.asked.append(channel)
        return ""


def test_identity_is_asked_about_the_platform_never_about_the_bot():
    """Turnstone channel links key on channel_type; a bot address would resolve nobody."""
    from turnstone_gateway.approvals import ApprovalHandler

    cfg = cfg_with({"console": {"enabled": True}})
    state = State(":memory:")
    core = Core(cfg, state, {})
    identity = RecordingIdentity()
    core.identity = identity
    handler = ApprovalHandler(cfg, state, None, "gateway-token", core)

    handler._submitter("telegram/adam", "644")
    assert identity.asked, "identity was never asked at all"
    assert all(a == "telegram" for a in identity.asked), identity.asked

    identity.asked.clear()
    handler._submitter("discord/default", "508")
    assert identity.asked and all(a == "discord" for a in identity.asked), identity.asked


def test_delivery_rows_from_before_bots_are_moved_once_and_only_once():
    state = State(":memory:")
    state.save_delivery("approval_required", "k1", "telegram", "ref-1", "e1")
    state.save_delivery("approval_required", "k1", "discord", "ref-2", "e2")
    state.save_delivery("approval_required", "k2", "telegram/adam", "ref-3", "e3")

    assert state.migrate_addresses() == 2
    assert state.deliveries("approval_required", "k1") == {"telegram/default": "ref-1",
                                                           "discord/default": "ref-2"}
    assert state.deliveries("approval_required", "k2") == {"telegram/adam": "ref-3"}
    assert state.migrate_addresses() == 0          # idempotent: nothing left to move


def test_the_startup_warnings_accept_a_bot_address_and_still_catch_a_typo():
    from turnstone_gateway.config import warnings

    cfg = cfg_with({"telegram": {"enabled": True, "bots": [{"bot_id": "default"}, {"bot_id": "adam"}]}},
                   notifications={"job_finished": {"enabled": True, "channels": ["telegram/adam"]},
                                  "job_failed": {"enabled": True, "channels": ["telegram"]},
                                  "mute_ended": {"enabled": True, "channels": ["telegram/nope", "slack"]}})
    said = warnings(cfg, frozenset())
    assert not any("job_finished" in w for w in said)
    assert not any("job_failed" in w for w in said)
    assert any("telegram/nope" in w and "bot" in w for w in said)
    assert any("slack" in w and "channel" in w for w in said)


# every bot must have an admin (Alex, 2026-11-17 13:44) -------------------------

def core_for(bots):
    """A real Core over real console channels, with the roles wired up."""
    from turnstone_gateway.people import People

    cfg = cfg_with({"telegram": {"enabled": True, "bots": bots}})
    state = State(":memory:")
    built = {at: ConsoleChannel(Entry(name=at, enabled=True, settings=bot.settings))
             for at, _entry, bot in cfg.enabled_bots()}
    core = Core(cfg, state, built)
    core.people = People(state, cfg)
    return core


def test_a_bot_without_an_admin_does_not_start_and_says_why():
    core = core_for([{"bot_id": "default", "bot_admin_id": ["644"]},
                     {"bot_id": "orphan"}])

    async def body():
        pass

    run(core, body)
    assert "telegram/default" in core.channels
    assert "telegram/orphan" not in core.channels, "a bot with no admin was allowed to start"
    why = core.failed["telegram/orphan"]
    assert "no admin" in why and "bot_admin_id" in why


def test_one_orphan_bot_does_not_stop_the_others():
    core = core_for([{"bot_id": "orphan"}, {"bot_id": "good", "bot_admin_id": ["644"]}])

    async def body():
        await core.publish(Event(type="job_finished", text="x", source=WS))

    run(core, body)
    assert set(core.channels) == {"telegram/good"}
    assert len(core.channels["telegram/good"].sent) == 1


def test_an_admin_added_from_chat_is_enough_to_start():
    """Otherwise adding an admin from chat and restarting would kill the bot."""
    core = core_for([{"bot_id": "default", "bot_admin_id": ["644"]}, {"bot_id": "second"}])
    core.people.add("telegram/second", "111", "admin", "telegram/default:644")

    async def body():
        pass

    run(core, body)
    assert "telegram/second" in core.channels
    assert core.failed == {}


def test_the_console_needs_no_admin_because_nobody_talks_to_it():
    core = core_with(["console/default"])[0]

    async def body():
        await core.publish(Event(type="job_finished", text="x", source=WS))

    run(core, body)
    assert "console/default" in core.channels
