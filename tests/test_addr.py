"""v2.0 H.14 step 1: addressing one bot as (channel, bot_id)."""
import pytest

from turnstone_gateway.addr import (DEFAULT_BOT, AddressError, address, bot_id_of, channel_of,
                                    is_address, split, upgrade, valid_part)


def test_an_address_round_trips():
    assert address("telegram", "adam") == "telegram/adam"
    assert split("telegram/adam") == ("telegram", "adam")
    assert channel_of("telegram/adam") == "telegram"
    assert bot_id_of("telegram/adam") == "adam"


def test_the_bot_id_defaults():
    assert address("discord") == f"discord/{DEFAULT_BOT}"


def test_a_key_from_before_bots_reads_as_the_default_bot():
    """v1 stored a bare channel name as the whole address."""
    assert split("telegram") == ("telegram", DEFAULT_BOT)
    assert channel_of("telegram") == "telegram"
    assert upgrade("telegram") == "telegram/default"


def test_upgrading_twice_changes_nothing():
    assert upgrade(upgrade("discord")) == "discord/default"
    assert upgrade("telegram/adam") == "telegram/adam"


def test_a_colon_can_never_reach_an_address():
    """Mute scopes are stored as mute:<address>:<target> and split on the first colon."""
    with pytest.raises(AddressError):
        address("telegram", "a:b")
    with pytest.raises(AddressError):
        address("tele:gram", "adam")


def test_parts_that_would_not_survive_being_a_key_are_refused():
    for bad in ("", ".", "..", "a/b", "a b", "a:b", "a,b", "א"):
        assert valid_part(bad) is False, bad
        with pytest.raises(AddressError):
            address("telegram", bad)


def test_is_address_separates_a_channel_name_from_one_bot():
    assert is_address("telegram/adam") is True
    assert is_address("telegram") is False
    assert is_address("telegram/") is False
    assert is_address("/adam") is False
    assert is_address("telegram/a/b") is False
