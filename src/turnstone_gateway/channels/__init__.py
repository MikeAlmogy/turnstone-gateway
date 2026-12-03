"""Channels: one module per messaging app, behind one small interface.

Adding a channel = add a module to this package that calls `register("name", factory)` at
import time, and add an entry `channels.name` to the config. No core changes.
"""
from __future__ import annotations

import importlib
import pkgutil
from dataclasses import replace
from typing import Any, Callable, Mapping, Protocol

from ..addr import address
from ..config import ConfigError, Entry
from ..events import Event


class Channel(Protocol):
    name: str          # the platform: "telegram", "discord", "console"
    addr: str          # this bot's address: "telegram/default". Set by `build`.

    async def start(self, core: Any) -> None: ...

    async def stop(self) -> None: ...

    async def send(self, event: Event) -> str:
        """Deliver a new message. Returns a delivery ref the channel can later use to edit it."""
        ...

    async def update(self, ref: str, event: Event) -> None:
        """Edit a message that was delivered earlier (e.g. mark an approval as handled)."""
        ...


Factory = Callable[[Entry], Channel]
_FACTORIES: dict[str, Factory] = {}


def register(name: str, factory: Factory) -> None:
    _FACTORIES[name] = factory


def known() -> list[str]:
    discover()
    return sorted(_FACTORIES)


def discover() -> None:
    """Import every module of this package so each can register itself."""
    for module in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{module.name}")


def build(entries: Mapping[str, Entry]) -> dict[str, Channel]:
    """One instance per BOT, keyed by its address ("telegram/default").

    A channel is the platform and chooses the class; a bot is one connection on it and gets its own
    instance, its own token and its own people (H.14). The class is handed an `Entry` carrying that
    bot's settings, so channel modules keep reading `entry.settings` and know nothing about bots
    beyond their own address.

    An enabled entry without a module is a config error.
    """
    discover()
    out: dict[str, Channel] = {}
    for entry in entries.values():
        if not entry.enabled:
            continue
        factory = _FACTORIES.get(entry.name)
        if factory is None:
            raise ConfigError(
                f"channel `{entry.name}` is enabled in the config but there is no such channel "
                f"module (known: {', '.join(sorted(_FACTORIES)) or 'none'})"
            )
        for bot in entry.bots:
            at = address(entry.name, bot.bot_id)
            instance = factory(replace(entry, settings=bot.settings))
            instance.addr = at          # how the gateway names this bot everywhere
            out[at] = instance
    return out
