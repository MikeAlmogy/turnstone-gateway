"""One name for one bot: the pair (channel, bot_id) written as a single key.

Until v2.0 a place was addressed by its channel name alone -- "telegram" -- because there was one
bot per channel. H.14 allows several, so every key that used to hold a channel name now holds an
address: the channel registry in core, the delivery bookkeeping in state, mute scopes, audit actors.

**Why "/" and not ":"** -- mute scopes are stored as `mute:<address>:<target>` and split on the
first colon. An address with a colon in it would be read back as a channel whose target is
"default:all", and a mute would silence the wrong thing.

**Why the channel part stays usable on its own** -- Turnstone's channel links key on `channel_type`
("telegram", "discord") and know nothing about bots. Identity and directory lookups must pass
`channel_of(addr)`, never the whole address, or nobody resolves and the bot talks to no one.
"""
from __future__ import annotations

import re

SEP = "/"
DEFAULT_BOT = "default"
_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")


class AddressError(Exception):
    """A channel name or bot id that cannot be used. The message is safe to show."""


def valid_part(value: str) -> bool:
    """A channel name or bot id that survives being a dict key, a file name and a key fragment."""
    return bool(value) and value not in {".", ".."} and bool(_SAFE.match(value))


def address(channel: str, bot_id: str = DEFAULT_BOT) -> str:
    """("telegram", "adam") -> "telegram/adam". Raises on anything that would not round-trip."""
    if not valid_part(channel):
        raise AddressError(f"channel name {channel!r} may hold only letters, digits, dot, dash "
                           "and underscore")
    if not valid_part(bot_id):
        raise AddressError(f"bot id {bot_id!r} may hold only letters, digits, dot, dash "
                           "and underscore")
    return f"{channel}{SEP}{bot_id}"


def split(addr: str) -> tuple[str, str]:
    """"telegram/adam" -> ("telegram", "adam").

    Lenient on purpose: it also reads keys written before bots existed, where the whole address was
    a bare channel name, and answers "default" for the bot.
    """
    channel, sep, bot_id = addr.partition(SEP)
    return channel, (bot_id if sep else DEFAULT_BOT)


def channel_of(addr: str) -> str:
    """The platform. This is what Turnstone's channel links key on -- never the whole address."""
    return split(addr)[0]


def bot_id_of(addr: str) -> str:
    return split(addr)[1]


def is_address(value: str) -> bool:
    """True for a full, well-formed address. False for a bare channel name and for rubbish.

    Used where a config value may name either a channel ("telegram", meaning all of its bots) or
    one bot ("telegram/adam").
    """
    if SEP not in value:
        return False
    channel, _, bot_id = value.partition(SEP)
    return valid_part(channel) and valid_part(bot_id)


def upgrade(addr: str) -> str:
    """A key written before bots existed gets the default bot: "telegram" -> "telegram/default".

    Used when reading v1 delivery rows and mute keys. Anything already an address is returned as
    it is, so running it twice is harmless.
    """
    return addr if SEP in addr else address(*split(addr))


def label(addr: str) -> str:
    """The address as a person should read it: "telegram", or "telegram/adam" for a named bot.

    Internally every key carries the bot. In a message that is noise while there is one bot per
    channel, which is the normal case, so the default bot prints as the bare channel name.
    """
    channel, bot_id = split(addr)
    return channel if bot_id == DEFAULT_BOT else f"{channel}{SEP}{bot_id}"
