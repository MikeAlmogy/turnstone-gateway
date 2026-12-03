"""v2.0 H.14 step 2: a `bots:` list under each channel, and the migration of the old single block."""
import pytest

from turnstone_gateway.config import ConfigError, parse_config

BASE = {"turnstone": {"url": "http://x"}}


def cfg(channels):
    return parse_config({**BASE, "channels": channels})


def test_a_file_written_before_bots_becomes_one_bot_called_default():
    """The whole point of the migration: today's config must parse unchanged."""
    c = cfg({"telegram": {"enabled": True, "token_file": "/run/secrets/tg",
                          "allowed_user_ids": ["644"], "identity_source": "both"}})
    entry = c.channels["telegram"]
    assert [b.bot_id for b in entry.bots] == ["default"]
    bot = entry.bots[0]
    assert bot.settings["token_file"] == "/run/secrets/tg"
    assert bot.settings["allowed_user_ids"] == ["644"]
    assert bot.settings["identity_source"] == "both"


def test_the_migration_is_additive_so_nothing_that_reads_the_channel_breaks():
    """`bots` is added; the channel keeps every setting it had, for code not yet moved over."""
    c = cfg({"telegram": {"enabled": True, "token_file": "/run/secrets/tg",
                          "identity_source": "directory"}})
    entry = c.channels["telegram"]
    assert entry.settings["token_file"] == "/run/secrets/tg"
    assert entry.settings["identity_source"] == "directory"
    assert entry.bots[0].settings["token_file"] == "/run/secrets/tg"


def test_several_bots_each_keep_their_own_settings():
    c = cfg({"telegram": {"enabled": True, "identity_source": "both", "bots": [
        {"bot_id": "default", "token_file": "/run/secrets/tg", "bot_admin_id": "644"},
        {"bot_id": "adam", "token_file": "/run/secrets/adam", "bot_admin_id": ["111", "222"]},
    ]}})
    bots = {b.bot_id: b for b in c.channels["telegram"].bots}
    assert set(bots) == {"default", "adam"}
    assert bots["default"].settings["token_file"] == "/run/secrets/tg"
    assert bots["adam"].settings["token_file"] == "/run/secrets/adam"
    assert bots["default"].settings["bot_admin_id"] == ["644"]
    assert bots["adam"].settings["bot_admin_id"] == ["111", "222"]
    # a channel-level setting is inherited by every bot
    assert all(b.settings["identity_source"] == "both" for b in bots.values())


def test_a_bot_setting_wins_over_the_channel_setting():
    c = cfg({"telegram": {"enabled": True, "identity_source": "both", "bots": [
        {"bot_id": "strict", "token_file": "/t", "identity_source": "directory"},
    ]}})
    assert c.channels["telegram"].bots[0].settings["identity_source"] == "directory"


def test_a_bot_specific_key_at_channel_level_is_refused_when_bots_are_listed():
    """Silently inheriting it would give two bots one token, or one person's id over another's bot."""
    with pytest.raises(ConfigError) as exc:
        cfg({"telegram": {"enabled": True, "token_file": "/shared", "bots": [
            {"bot_id": "a"}, {"bot_id": "b"}]}})
    assert "token_file" in str(exc.value) and "Move it into the bot" in str(exc.value)


def test_two_bots_with_the_same_name_are_refused():
    with pytest.raises(ConfigError) as exc:
        cfg({"telegram": {"enabled": True, "bots": [{"bot_id": "a"}, {"bot_id": "a"}]}})
    assert "two bots called" in str(exc.value)


def test_a_bot_id_that_would_not_survive_being_a_key_is_refused():
    for bad in ("a/b", "a:b", "a b", ".."):
        with pytest.raises(ConfigError):
            cfg({"telegram": {"enabled": True, "bots": [{"bot_id": bad}]}})


def test_a_bot_without_a_name_and_an_empty_list_are_refused():
    with pytest.raises(ConfigError):
        cfg({"telegram": {"enabled": True, "bots": [{"token_file": "/t"}]}})
    with pytest.raises(ConfigError):
        cfg({"telegram": {"enabled": True, "bots": []}})


def test_the_old_discord_key_channel_id_is_read_as_room_id(caplog):
    with caplog.at_level("WARNING", logger="turnstone_gateway.config"):
        c = cfg({"discord": {"enabled": True, "channel_id": "157070"}})
    bot = c.channels["discord"].bots[0]
    assert bot.settings["room_id"] == "157070"
    assert "channel_id" not in bot.settings
    assert any("now called" in r.getMessage() for r in caplog.records)


def test_the_old_admin_key_is_read_as_bot_admin_id(caplog):
    with caplog.at_level("WARNING", logger="turnstone_gateway.config"):
        c = cfg({"telegram": {"enabled": True, "admin_user_ids": ["644", "777"]}})
    bot = c.channels["telegram"].bots[0]
    assert bot.settings["bot_admin_id"] == ["644", "777"]
    assert "admin_user_ids" not in bot.settings


def test_one_admin_id_given_as_a_bare_value_becomes_a_list():
    c = cfg({"telegram": {"enabled": True, "bot_admin_id": 100000001}})
    assert c.channels["telegram"].bots[0].settings["bot_admin_id"] == ["100000001"]


def test_a_nonsense_admin_value_is_refused():
    with pytest.raises(ConfigError):
        cfg({"telegram": {"enabled": True, "bot_admin_id": {"a": 1}}})


def test_enabled_bots_lists_addresses_and_skips_disabled_channels():
    c = cfg({"telegram": {"enabled": True, "bots": [{"bot_id": "default"}, {"bot_id": "adam"}]},
             "discord": {"enabled": False, "bots": [{"bot_id": "default"}]}})
    assert [a for a, _, _ in c.enabled_bots()] == ["telegram/default", "telegram/adam"]
