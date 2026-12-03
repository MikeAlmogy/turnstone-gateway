import asyncio

import pytest

from turnstone_gateway import channels
from turnstone_gateway.channels.discord_render import (HANDLED_COLOUR, button_id, is_allowed, parse_button_id, render)
from turnstone_gateway.config import ConfigError, parse_config
from turnstone_gateway.events import Action, Event

KEY = "a" * 32 + ":" + "b" * 32
SETTINGS = {"allowed_user_ids": ["200000000000000001"], "mention_on": ["approval_required", "job_failed"]}


def test_button_ids_round_trip_and_fit_discord():
    for action in ("approve", "deny", "always"):
        cid = button_id(action, KEY)
        assert len(cid) <= 100 and parse_button_id(cid) == (action, KEY)
    assert parse_button_id("someone-elses-button") is None and parse_button_id("tg||x") is None
    assert parse_button_id("") is None and parse_button_id("xx|approve|k") is None
    with pytest.raises(ValueError):
        button_id("approve", "k" * 120)


def test_allowlist_is_deny_by_default():
    assert is_allowed(200000000000000001, SETTINGS) and is_allowed("200000000000000001", SETTINGS)
    assert not is_allowed(1, SETTINGS) and not is_allowed(200000000000000001, {}) and not is_allowed("", {"allowed_user_ids": [""]})


def test_approval_renders_buttons_mention_and_warning_colour():
    actions = (Action("approve", "Approve", "positive"), Action("deny", "Deny", "danger"), Action("always", "Always approve"))
    event = Event(type="approval_required", title="Approval needed: Docs Index Setup", text="bash: rm -rf build\nJudge: review",
                  severity="warning", key=KEY, actions=actions)
    r = render(event, SETTINGS)
    assert r.title.endswith("Approval needed: Docs Index Setup") and r.text.startswith("bash: rm -rf build")
    assert [(b.label, b.style) for b in r.buttons] == [("Approve", "positive"), ("Deny", "danger"), ("Always approve", "default")]
    assert parse_button_id(r.buttons[2].custom_id) == ("always", KEY)
    assert r.mention == "<@200000000000000001>" and r.colour == 0xF1C40F


def test_other_messages_have_no_buttons_and_no_mention_unless_configured():
    done = render(Event(type="job_finished", title="Finished: X", text="ok"), SETTINGS)
    failed = render(Event(type="job_failed", text="boom", severity="critical"), SETTINGS)
    handled = render(Event(type="approval_handled", text="Handled elsewhere.", key=KEY), SETTINGS)
    assert done.buttons == () and done.mention == "" and done.colour == 0x3498DB
    assert failed.mention == "<@200000000000000001>" and failed.colour == 0xE74C3C and "Job failed" in failed.title
    assert handled.colour == HANDLED_COLOUR and handled.buttons == ()


def test_long_text_is_clipped_to_discord_limits():
    r = render(Event(type="job_finished", title="T" * 400, text="x" * 9000), {})
    assert len(r.title) <= 256 and len(r.text) <= 4000 and r.text.endswith("...")


def test_discord_channel_refuses_to_start_without_room_id_or_token(monkeypatch):
    cfg = parse_config({"turnstone": {"url": "http://x"},
                        "channels": {"discord": {"enabled": True, "room_id": "", "token_env": "TG_TEST_DISCORD"}}})
    channel = channels.build(cfg.channels)["discord/default"]
    with pytest.raises(ConfigError, match="room_id"):
        asyncio.run(channel.start(None))
    channel.room_id = "123"
    monkeypatch.delenv("TG_TEST_DISCORD", raising=False)
    with pytest.raises(ConfigError, match="TG_TEST_DISCORD"):
        asyncio.run(channel.start(None))


def test_the_old_channel_id_key_still_names_the_room():
    """An existing config keeps working; config.py logs the rename warning."""
    cfg = parse_config({"turnstone": {"url": "http://x"},
                        "channels": {"discord": {"enabled": True, "channel_id": "157070"}}})
    assert channels.build(cfg.channels)["discord/default"].room_id == "157070"


def test_long_command_replies_are_split_at_line_breaks_not_cut():
    from turnstone_gateway.channels.discord import _split

    assert _split("") == [] and _split("short") == ["short"]
    lines = "\n".join(f"- session number {i}" for i in range(200))
    parts = _split(lines)
    assert len(parts) > 1 and all(len(p) <= 1900 for p in parts)
    assert "".join(p.replace("\n", "") for p in parts) == lines.replace("\n", "")   # nothing lost
    assert parts[0].startswith("- session number 0") and parts[0].endswith(tuple("0123456789"))
    one_long_line = "x" * 5000
    assert len(_split(one_long_line)) == 3 and "".join(_split(one_long_line)) == one_long_line
