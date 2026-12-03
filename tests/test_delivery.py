"""v2.0 step 5: where an approval card goes - the group, or the admins privately (H.9a)."""
import asyncio

import pytest

from turnstone_gateway import channels, delivery
from turnstone_gateway.commands import Commands
from turnstone_gateway.config import ConfigError, parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.events import Action, Event
from turnstone_gateway.health import HealthState
from turnstone_gateway.people import ADMIN, People
from turnstone_gateway.state import State

ADDR = "telegram/default"
ALEX, JOHN, ADAM = "644", "222", "111"
KEY = "a" * 32 + ":" + "b" * 32


def approval():
    return Event(type="approval_required", title="Approval needed", text="rm -rf /tmp/x", key=KEY,
                 actions=(Action(id="approve", label="Approve"), Action(id="deny", label="Deny")))


def config(mode=None, bots=None):
    bot = {"bot_id": "default", "bot_admin_id": [ALEX], "allowed_user_ids": [JOHN]}
    if mode is not None:
        bot["approval_delivery"] = mode
    return parse_config({"turnstone": {"url": "http://x"},
                         "channels": {"telegram": {"enabled": True, "bots": bots or [bot]}},
                         "notifications": {"approval_required": {"enabled": True},
                                           "job_finished": {"enabled": True}}})


# the setting itself ---------------------------------------------------------------
def test_group_is_the_default_so_v1_behaviour_is_unchanged():
    assert delivery.configured({}) == delivery.GROUP
    assert delivery.configured(None) == delivery.GROUP
    assert delivery.mode(State(":memory:"), ADDR, {}) == delivery.GROUP


def test_the_file_can_ask_for_direct():
    cfg = config("direct")
    _at, _entry, bot = cfg.enabled_bots()[0]
    assert delivery.configured(bot.settings) == delivery.DIRECT
    assert delivery.mode(State(":memory:"), ADDR, bot.settings) == delivery.DIRECT


def test_an_unknown_mode_in_the_file_is_refused_by_name():
    with pytest.raises(ConfigError) as exc:
        config("whisper")
    assert "approval_delivery" in str(exc.value) and "whisper" in str(exc.value)


def test_the_mode_is_read_case_and_space_insensitively():
    cfg = config(" DIRECT ")
    _at, _entry, bot = cfg.enabled_bots()[0]
    assert bot.settings["approval_delivery"] == "direct"


def test_what_chat_set_beats_what_the_file_says_and_survives_a_restart():
    state, cfg = State(":memory:"), config("direct")
    _at, _entry, bot = cfg.enabled_bots()[0]
    said = delivery.set_mode(state, ADDR, delivery.GROUP, f"{ADDR}:{ALEX}")
    assert "group" in said
    assert delivery.mode(state, ADDR, bot.settings) == delivery.GROUP
    assert state.audit_tail()[-1]["action"] == "approval_delivery"
    # a fresh read over the same database, as if the gateway had restarted
    assert delivery.mode(state, ADDR, bot.settings) == delivery.GROUP


def test_each_bot_keeps_its_own_setting():
    state = State(":memory:")
    delivery.set_mode(state, "telegram/default", delivery.DIRECT, "x")
    assert delivery.mode(state, "telegram/default", {}) == delivery.DIRECT
    assert delivery.mode(state, "telegram/adam", {}) == delivery.GROUP


def test_set_mode_refuses_nonsense_without_changing_anything():
    state = State(":memory:")
    said = delivery.set_mode(state, ADDR, "sideways", "x")
    assert "group" in said and "direct" in said
    assert delivery.mode(state, ADDR, {}) == delivery.GROUP
    assert state.audit_tail() == []


# who the core picks ---------------------------------------------------------------
def core_with(mode=None):
    cfg = config(mode)
    state = State(":memory:")
    core = Core(cfg, state, {})
    core.people = People(state, cfg)
    return core, state


def test_direct_names_the_admins_only():
    core, _ = core_with("direct")
    assert core.direct_to(ADDR, approval()) == [ALEX]


def test_group_names_nobody_so_the_channel_uses_its_normal_audience():
    core, _ = core_with("group")
    assert core.direct_to(ADDR, approval()) == []


def test_only_approvals_are_ever_sent_privately():
    """A job that finished is news, not a decision: everybody who gets news still gets it."""
    core, _ = core_with("direct")
    assert core.direct_to(ADDR, Event(type="job_finished", title="done", text="x")) == []


def test_an_admin_added_from_chat_is_included_at_once():
    core, _ = core_with("direct")
    core.people.add(ADDR, ADAM, ADMIN, f"{ADDR}:{ALEX}")
    assert core.direct_to(ADDR, approval()) == [ADAM, ALEX]


def test_the_bot_settings_of_one_address_are_not_another_bots():
    cfg = config(bots=[{"bot_id": "default", "bot_admin_id": [ALEX], "approval_delivery": "direct"},
                       {"bot_id": "adam", "bot_admin_id": [ADAM]}])
    state = State(":memory:")
    core = Core(cfg, state, {})
    core.people = People(state, cfg)
    assert core.bot_settings("telegram/default")["approval_delivery"] == "direct"
    assert "approval_delivery" not in core.bot_settings("telegram/adam")
    assert core.direct_to("telegram/default", approval()) == [ALEX]
    assert core.direct_to("telegram/adam", approval()) == []


# Telegram: the audience, and never losing a card ----------------------------------
class FakeApi:
    """Only what `send` needs. `blocked` is a user who never pressed Start (403)."""

    def __init__(self):
        self.calls, self.blocked, self.next_id = [], set(), 100

    async def __call__(self, method, params=None, http_timeout=20.0):
        from turnstone_gateway.channels.telegram import TelegramError
        params = params or {}
        self.calls.append((method, params))
        if method == "sendMessage":
            if str(params["chat_id"]) in self.blocked:
                raise TelegramError("Forbidden: bot can't initiate conversation with a user", 403)
            self.next_id += 1
            return {"message_id": self.next_id}
        return True

    def sent_to(self):
        return sorted(str(p["chat_id"]) for m, p in self.calls if m == "sendMessage")

    def texts(self):
        return [p["text"] for m, p in self.calls if m == "sendMessage"]


def telegram(monkeypatch, mode=None):
    monkeypatch.setenv("TELEGRAM_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_AUTH_USER_ID", f"{ALEX},{JOHN}")
    cfg = config(mode)
    built = channels.build(cfg.channels)
    state = State(":memory:")
    core = Core(cfg, state, built)
    core.people = People(state, cfg)
    bot = built[ADDR]
    bot._core = core
    bot.allowed = {ALEX, JOHN}
    api = FakeApi()
    bot._transport = api
    return core, bot, api


def test_group_delivers_to_everyone(monkeypatch):
    _core, bot, api = telegram(monkeypatch, "group")
    asyncio.run(bot.send(approval()))
    assert api.sent_to() == [JOHN, ALEX]


def test_direct_delivers_to_the_admin_only(monkeypatch):
    _core, bot, api = telegram(monkeypatch, "direct")
    ref = asyncio.run(bot.send(approval()))
    assert api.sent_to() == [ALEX]
    assert ref.startswith(ALEX + ":")


def test_direct_does_not_change_other_news(monkeypatch):
    _core, bot, api = telegram(monkeypatch, "direct")
    asyncio.run(bot.send(Event(type="job_finished", title="done", text="x")))
    assert api.sent_to() == [JOHN, ALEX]


def test_an_approval_is_never_lost_when_no_admin_can_be_reached(monkeypatch):
    """The whole point of H.9a's safety net: a card nowhere means an agent waits forever."""
    _core, bot, api = telegram(monkeypatch, "direct")
    api.blocked.add(ALEX)
    asyncio.run(bot.send(approval()))
    assert api.sent_to() == [JOHN, ALEX, ALEX]          # the admin was tried, then everybody
    assert any("went to everyone" in t for t in api.texts())


def test_a_card_that_reaches_one_admin_does_not_also_go_to_the_group(monkeypatch):
    _core, bot, api = telegram(monkeypatch, "direct")
    bot._core.people.add(ADDR, ADAM, ADMIN, "x")
    api.blocked.add(ADAM)
    asyncio.run(bot.send(approval()))
    assert api.sent_to() == [ADAM, ALEX]                # ADAM failed, ALEX worked, no group send
    assert not any("went to everyone" in t for t in api.texts())


def test_delivery_fails_loudly_only_when_nobody_at_all_can_be_reached(monkeypatch):
    from turnstone_gateway.channels.telegram import TelegramError
    _core, bot, api = telegram(monkeypatch, "direct")
    api.blocked |= {ALEX, JOHN}
    with pytest.raises(TelegramError):
        asyncio.run(bot.send(approval()))


def test_an_admin_added_from_chat_can_be_messaged(monkeypatch):
    """The guard used to read the startup allowlist only, so a new admin was unreachable."""
    _core, bot, api = telegram(monkeypatch, "direct")
    bot._core.people.add(ADDR, ADAM, ADMIN, "x")
    assert bot._may_write_to(ADAM) is True
    asyncio.run(bot.send(approval()))
    assert ADAM in api.sent_to()


def test_a_stranger_is_still_refused(monkeypatch):
    _core, bot, _api = telegram(monkeypatch, "group")
    assert bot._may_write_to("999999") is False


# the /approvals command -----------------------------------------------------------
def commands(mode=None):
    cfg = config(mode)
    state = State(":memory:")
    cmds = Commands(cfg, state, HealthState(), None, None, token="t")
    cmds.people = People(state, cfg)
    return cmds, state


def ask(cmds, user=ALEX, **args):
    return asyncio.run(cmds.run(ADDR, user, "approvals", args))


def test_approvals_on_its_own_says_where_they_go():
    cmds, _ = commands("group")
    assert "group" in ask(cmds)
    cmds, _ = commands("direct")
    assert "privately" in ask(cmds)


def test_an_admin_can_change_it_and_it_takes_effect_at_once():
    cmds, state = commands("group")
    said = ask(cmds, mode="direct")
    assert "privately" in said
    assert delivery.mode(state, ADDR, cmds._bot_settings(ADDR)) == delivery.DIRECT


def test_a_plain_user_cannot_change_it_but_may_still_look():
    cmds, state = commands("group")
    said = ask(cmds, user=JOHN, mode="direct")
    assert "Only an admin" in said
    assert delivery.mode(state, ADDR, cmds._bot_settings(ADDR)) == delivery.GROUP
    assert "group" in ask(cmds, user=JOHN)


def test_a_bad_word_is_refused_with_the_two_choices():
    cmds, state = commands("group")
    said = ask(cmds, mode="sideways")
    assert "group" in said and "direct" in said
    assert delivery.mode(state, ADDR, cmds._bot_settings(ADDR)) == delivery.GROUP


def test_the_change_is_audited():
    cmds, state = commands("group")
    ask(cmds, mode="direct")
    actions = [row["action"] for row in state.audit_tail()]
    assert "approval_delivery" in actions and "command:approvals" in actions


def test_the_typed_form_is_parsed():
    from turnstone_gateway.commands import parse_text_command
    assert parse_text_command("/approvals") == ("approvals", {"mode": ""})
    assert parse_text_command("/approvals DIRECT") == ("approvals", {"mode": "direct"})


def test_the_command_is_offered_in_both_help_texts():
    cmds, _ = commands()
    for channel in ("telegram/default", "discord/default"):
        assert "/approvals" in asyncio.run(cmds.run(channel, ALEX, "help", {}))
