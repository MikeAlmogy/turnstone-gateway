"""Muting: per channel, per session, with or without an end time.

The channel you type in is the boundary (Alex, 2026-11-16): muting Discord must not silence
Telegram. So these tests run two channels and check both sides of every mute.
"""
import asyncio
import json
import time

import pytest

from turnstone_gateway.channels.console import ConsoleChannel
from turnstone_gateway.commands import Commands, parse_text_command
from turnstone_gateway.config import Entry, parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.events import Event
from turnstone_gateway.health import HealthState
from turnstone_gateway.mute import ALL, Mute, human_minutes, scope
from turnstone_gateway.state import State

WS, OTHER_WS = "a" * 32, "b" * 32
ROWS = [{"id": WS, "name": "Docs Index Setup", "kind": "coordinator", "state": "idle"},
        {"id": OTHER_WS, "name": "Chapter Audit", "kind": "interactive", "state": "thinking"}]


class FakeClient:
    def personas(self): return {"personas": []}
    def models(self): return {"models": [], "default_alias": ""}
    def cluster_workstreams(self, **_): return {"workstreams": ROWS}
    def cluster_snapshot(self): return {"nodes": [], "overview": {"states": {}}}


def setup(reannounced=None):
    """Two channels named discord and telegram. Both are ConsoleChannel: Core routes by the
    dict key, not by the channel class, so this is enough to test channel isolation."""
    cfg = parse_config({"turnstone": {"url": "http://x"}, "channels": {"console": {"enabled": True}},
                        "notifications": {n: {"enabled": True} for n in
                                          ("approval_required", "job_finished", "job_failed", "mute_ended",
                                           "turnstone_down")}})
    discord = ConsoleChannel(Entry(name="discord", enabled=True, settings={}))
    telegram = ConsoleChannel(Entry(name="telegram", enabled=True, settings={}))
    core = Core(cfg, State(":memory:"), {"discord": discord, "telegram": telegram})
    core.mute = Mute(core.state, core)

    async def on_unmute(ws_id, channel=""):
        if reannounced is not None:
            reannounced.append((ws_id, channel))
        return 1 if reannounced is not None else 0

    core.on_unmute = on_unmute
    cmds = Commands(cfg, core.state, HealthState(), FakeClient(), None, token="t")
    cmds.mute = core.mute
    core.commands = cmds
    return core, discord, telegram, cmds


def run(core, body):
    async def go():
        await core.start()
        try:
            await body()
            await core.drain()
        finally:
            await core.stop()
    asyncio.run(go())


def session_event(ws=WS, type_="job_finished"):
    return Event(type=type_, text="x", source=ws, data={"ws_id": ws})


@pytest.mark.parametrize("text, expected", [
    ("/mute", ("mute", {"session": ""})),
    ("/mute 30", ("mute", {"minutes": "30", "session": ""})),
    ("/mute Docs Index Setup", ("mute", {"session": "Docs Index Setup"})),
    ("/mute Docs Index Setup 45", ("mute", {"minutes": "45", "session": "Docs Index Setup"})),
    ("/unmute", ("unmute", {"session": ""})),
    ("/unmute Docs Index Setup", ("unmute", {"session": "Docs Index Setup"})),
])
def test_owner_syntax(text, expected):
    name, args = parse_text_command(text)
    assert (name, {k: v for k, v in args.items() if v}) == (expected[0], {k: v for k, v in expected[1].items() if v})


def test_muting_one_channel_leaves_the_other_talking():
    """The whole point. Alex muted from Discord on 2026-11-16 and Telegram went quiet too."""
    core, discord, telegram, cmds = setup()

    async def body():
        reply = await cmds.run("discord", "508", "mute", {})
        assert "on discord only" in reply
        assert "telegram still notifies you" in reply      # says what is still talking
        await core.publish(session_event())
        await core.publish(session_event(type_="job_failed"))

    run(core, body)
    assert discord.sent == []
    assert [e.type for e in telegram.sent] == ["job_finished", "job_failed"]


def test_you_cannot_reach_into_another_app_from_here():
    core, discord, telegram, cmds = setup()

    async def body():
        await cmds.run("discord", "508", "mute", {})
        assert set(core.mute.entries()) == {scope("discord", ALL)}
        # the same command in the other app is a separate mute
        await cmds.run("telegram", "644", "mute", {})
        assert set(core.mute.entries()) == {scope("discord", ALL), scope("telegram", ALL)}
        await cmds.run("discord", "508", "unmute", {})
        assert set(core.mute.entries()) == {scope("telegram", ALL)}

    run(core, body)


def test_unmuting_reports_what_was_missed_and_only_in_that_channel():
    core, discord, telegram, cmds = setup()

    async def body():
        assert "will be shown again" in await cmds.run("discord", "508", "mute", {})
        await core.publish(session_event())
        await core.publish(session_event(type_="job_failed"))
        await core.publish(Event(type="turnstone_down", text="down", source="watchdog"))
        assert discord.sent == []
        assert (await cmds.run("discord", "508", "unmute", {})).startswith("Unmuted")
        await core.drain()
        await core.publish(session_event())

    run(core, body)
    assert [e.type for e in discord.sent] == ["mute_ended", "job_finished"]
    summary = discord.sent[0]
    assert "3 notifications were held back" in summary.text
    assert "1 job failed" in summary.text and "1 job finished" in summary.text and "1 turnstone down" in summary.text
    assert "until you unmuted" in summary.text and "on discord" in summary.text
    # telegram was never muted, so it saw everything once and no summary
    assert [e.type for e in telegram.sent] == ["job_finished", "job_failed", "turnstone_down", "job_finished"]


def test_muting_one_session_leaves_the_others_alone_on_that_channel():
    core, discord, telegram, cmds = setup()

    async def body():
        reply = await cmds.run("discord", "508", "mute", {"session": "Docs Index Setup"})
        assert '"Docs Index Setup" here is muted with no end time' in reply
        assert "Other sessions still notify you here" in reply
        await core.publish(session_event(WS))
        await core.publish(session_event(OTHER_WS))
        await core.publish(Event(type="turnstone_down", text="down", source="watchdog"))

    run(core, body)
    assert [(e.type, e.source) for e in discord.sent] == [("job_finished", OTHER_WS),
                                                          ("turnstone_down", "watchdog")]
    assert len(telegram.sent) == 3                       # telegram was never muted


def test_a_timed_mute_ends_by_itself_and_says_so():
    core, discord, telegram, cmds = setup()

    async def body():
        assert "for 30 minutes" in await cmds.run("telegram", "644", "mute", {"minutes": "30"})
        await core.publish(session_event())
        key = "mute:" + scope("telegram", ALL)
        entry = json.loads(core.state.kv_get(key))
        entry["until"] = time.time() - 1                 # as if the 30 minutes had passed
        core.state.kv_set(key, json.dumps(entry))
        await core.mute.check_expired()
        await core.drain()
        await core.publish(session_event())

    run(core, body)
    assert [e.type for e in telegram.sent] == ["mute_ended", "job_finished"]
    assert "the time ran out" in telegram.sent[0].text
    assert "1 notification was held back" in telegram.sent[0].text


def test_the_re_announcement_is_aimed_at_the_channel_that_was_muted():
    """Only the muted channel missed the cards; the other one is already showing them."""
    seen = []
    core, discord, telegram, cmds = setup(reannounced=seen)

    async def body():
        await cmds.run("discord", "508", "mute", {"session": "Docs Index Setup"})
        await core.publish(session_event(WS, "approval_required"))
        await cmds.run("discord", "508", "unmute", {"session": "Docs Index Setup"})
        await core.drain()

    run(core, body)
    assert seen == [(WS, "discord")]                    # that session, that channel
    assert "1 approval is still waiting and it is shown again now" in discord.sent[0].text


def test_a_session_mute_ending_under_a_channel_mute_keeps_quiet_and_keeps_the_count():
    core, discord, telegram, cmds = setup()

    async def body():
        await cmds.run("discord", "508", "mute", {"session": "Docs Index Setup"})
        await core.publish(session_event(WS))
        await cmds.run("discord", "508", "mute", {})                   # the whole channel, on top
        reply = await cmds.run("discord", "508", "unmute", {"session": "Docs Index Setup"})
        assert "still muted" in reply
        await core.drain()
        assert discord.sent == []                                      # no summary while still muted
        await cmds.run("discord", "508", "unmute", {})

    run(core, body)
    assert [e.type for e in discord.sent] == ["mute_ended"]
    assert "1 notification was held back" in discord.sent[0].text      # the count was carried over


def test_unmuting_what_is_not_muted_and_bad_minutes():
    core, discord, telegram, cmds = setup()

    async def body():
        assert "Nothing is muted here" in await cmds.run("telegram", "644", "unmute", {})
        assert "not muted here" in await cmds.run("telegram", "644", "unmute", {"session": "Chapter Audit"})
        assert "above zero" in await cmds.run("telegram", "644", "mute", {"minutes": "0"})
        assert "not a number" in await cmds.run("telegram", "644", "mute", {"minutes": "soon"})
        assert "No running session matches" in await cmds.run("telegram", "644", "mute", {"session": "nope"})
        assert core.mute.entries() == {}
        await cmds.run("telegram", "644", "mute", {})
        assert "ignored" in await cmds.run("telegram", "644", "unmute", {"minutes": "30"})

    run(core, body)


def test_mute_survives_a_restart_and_shows_the_channel_in_status():
    core, discord, telegram, cmds = setup()
    state = core.state

    async def body():
        await cmds.run("discord", "508", "mute", {"session": "Docs Index Setup", "minutes": "45"})
        await cmds.run("telegram", "644", "mute", {"minutes": "60"})
        lines = core.mute.describe()
        assert lines[0].startswith("discord: \"Docs Index Setup\", another")
        assert lines[1].startswith("telegram: everything, another")
        assert "Muted: discord:" in await cmds.run("telegram", "644", "status", {})

    run(core, body)
    fresh = Mute(state, core)                                  # as if the gateway had restarted
    assert set(fresh.entries()) == {scope("discord", WS), scope("telegram", ALL)}
    assert fresh.hides(session_event(), "discord") == scope("discord", WS)
    assert fresh.hides(session_event(OTHER_WS), "discord") is None
    assert fresh.hides(session_event(OTHER_WS), "telegram") == scope("telegram", ALL)


def test_the_mute_summary_itself_can_never_be_muted():
    core, discord, telegram, cmds = setup()

    async def body():
        await cmds.run("telegram", "644", "mute", {})
        assert core.mute.hides(Event(type="mute_ended", text="x", source="gateway"), "telegram") is None

    run(core, body)


def test_human_minutes():
    assert human_minutes(30) == "1 minute" and human_minutes(120) == "2 minutes"
    assert human_minutes(45 * 60) == "45 minutes" and human_minutes(95 * 60) == "1h35m"


def test_a_bare_number_in_the_session_field_is_read_as_minutes():
    """Discord keeps `minutes` as a separate option, so `/mute 2` lands the 2 in the session field."""
    core, discord, telegram, cmds = setup()

    async def body():
        reply = await cmds.run("discord", "508", "mute", {"session": "2", "minutes": ""})
        assert "Everything here is muted for 2 minutes" in reply
        entry = json.loads(core.state.kv_get("mute:" + scope("discord", ALL)))
        assert entry["until"] is not None
        await cmds.run("discord", "508", "unmute", {})
        # a real session name that happens to contain digits is still a session
        await cmds.run("discord", "508", "mute", {"session": "Docs Index Setup", "minutes": "5"})
        assert set(core.mute.entries()) == {scope("discord", WS)}

    run(core, body)


def test_a_held_back_event_names_the_session_and_the_channel_in_the_log(caplog):
    """Coming back after a long mute, "3 job_failed" cannot say WHICH session fell over.

    Found live on 2026-11-16: a mute with no end time held three job_failed events, and the log
    could not say which sessions they came from without cross-checking the session list.
    """
    core, discord, telegram, cmds = setup()

    async def body():
        core.mute.start("discord", ALL, "", None, "discord:508")
        with caplog.at_level("INFO", logger="turnstone_gateway.core"):
            await core.publish(Event(type="job_failed", title="Error: Tiny Infra Probe",
                                     source=WS, text="The session reported an error."))

    run(core, body)
    held = [r for r in caplog.records if r.message == "held back while muted"]
    assert len(held) == 1
    assert held[0].source == WS
    assert held[0].title == "Error: Tiny Infra Probe"
    assert held[0].event_type == "job_failed"
    assert held[0].channel == "discord"
    assert discord.sent == [] and len(telegram.sent) == 1


def test_mutes_from_before_per_channel_muting_are_dropped():
    """An old key names no channel, so it can be neither described nor undone.

    Dropping it means one unexpected notification after an upgrade. Keeping it would mean
    unexplained silence, which is the failure this change exists to prevent.
    """
    core, discord, telegram, cmds = setup()
    core.state.kv_set("mute:all", json.dumps({"until": None, "since": time.time(), "name": ""}))
    core.state.kv_set("mute.held:all", json.dumps({"job_failed": 3}))
    core.state.kv_set("mute:" + scope("discord", ALL), json.dumps({"until": None, "since": time.time(), "name": ""}))

    assert core.mute.drop_legacy() == 1
    assert set(core.mute.entries()) == {scope("discord", ALL)}        # the new one is untouched
    assert core.state.kv_get("mute:all") is None
    assert core.state.kv_get("mute.held:all") is None
    assert core.mute.drop_legacy() == 0                               # nothing left to drop


def test_an_event_aimed_at_one_channel_reaches_only_that_channel():
    core, discord, telegram, cmds = setup()

    async def body():
        await core.publish(Event(type="job_finished", text="x", source=WS, only_bot="telegram"))

    run(core, body)
    assert discord.sent == [] and [e.type for e in telegram.sent] == ["job_finished"]
