"""Configuration: one YAML file. Secrets never live in the file; they come from the
environment or from a token file whose path is named in the file.

Nothing about users or tokens is hard-coded (decision Q1). Channels, notification types and
watchdog checks are all "entries": a name, an `enabled` switch and free settings, so new ones
can be added without touching this module (decision D4, modularity).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Optional, Union

import yaml

from .addr import DEFAULT_BOT, address, is_address, valid_part
from .delivery import MODES as DELIVERY_MODES

log = logging.getLogger(__name__)


def read_secret(env_name: str, file_path: str, what: str, env: Optional[Mapping[str, str]] = None) -> str:
    """A secret from its environment variable, or else from a file. Empty when neither is set.

    The file matters: an environment variable set through `env_file` is read by whatever runs
    `docker compose` (Dockge, for instance), and is silently dropped when that program cannot read
    the file. A mounted file is resolved by the Docker daemon on the host and always arrives.
    """
    env = os.environ if env is None else env
    value = (env.get(env_name) or "").strip()
    if value:
        return value
    if file_path:
        try:
            return Path(file_path).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        except OSError as exc:
            raise ConfigError(f"cannot read the {what} file {file_path}: {exc.strerror}") from None
    return ""


class ConfigError(Exception):
    """A problem in the configuration, with a message that is safe to show."""


@dataclass(frozen=True)
class Bot:
    """One connection to one place on a channel: a shared group, or one person's private group.

    A bot has its own token, its own admins and its own users, so two people can each have their
    own bot on the same channel without seeing each other's approvals (H.14).
    """

    bot_id: str
    settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Entry:
    """One channel, notification type or watchdog check."""

    name: str
    enabled: bool
    settings: Mapping[str, Any] = field(default_factory=dict)
    bots: tuple[Bot, ...] = ()        # channels only; always at least one after parsing


@dataclass(frozen=True)
class TurnstoneConfig:
    url: str
    token_env: str
    token_file: str
    verify_tls: Union[bool, str]
    poll_seconds: float
    debounce_seconds: float
    # Per-user tokens (v2.0). Empty means single-user: the gateway's own token is the only one.
    user_tokens_dir: str = ""
    user_token_env_prefix: str = ""


@dataclass(frozen=True)
class HealthConfig:
    host: str
    port: int


@dataclass(frozen=True)
class PhraserConfig:
    """Condensing long notifications through a PhraserAI service. See phraser.py.

    Off unless the environment variable named by `url_env` holds an address. `types` is the list
    of notification types to condense, each yes or no; a type not listed is not condensed.
    """

    url_env: str = "PHRASER_URL"
    token_env: str = "PHRASER_TOKEN"
    timeout_seconds: float = 10.0
    min_chars: int = 400                # shorter text is not worth a round trip
    max_input_chars: int = 8000         # longer text is cut (start and end kept) before it is sent
    max_lines: int = 4
    marker: str = "(summary)"           # closing line that says this is not the full text; "" = none
    types: Mapping[str, bool] = field(default_factory=lambda: {"job_finished": True})


@dataclass(frozen=True)
class Config:
    turnstone: TurnstoneConfig
    health: HealthConfig
    state_path: str
    log_level: str
    channels: Mapping[str, Entry]
    notifications: Mapping[str, Entry]
    checks: Mapping[str, Entry]
    path: str = ""                    # where it was read from, so /reload can read it again
    phraser: PhraserConfig = field(default_factory=PhraserConfig)

    def enabled(self, section: str) -> list[Entry]:
        """Enabled entries of `channels`, `notifications` or `checks`."""
        return [e for e in getattr(self, section).values() if e.enabled]

    def enabled_bots(self) -> list[tuple[str, Entry, "Bot"]]:
        """(address, channel entry, bot) for every bot of every enabled channel.

        This is the list the gateway actually runs: one connection per bot, not per channel.
        """
        return [(address(entry.name, bot.bot_id), entry, bot)
                for entry in self.enabled("channels") for bot in entry.bots]

    def token(self, env: Optional[Mapping[str, str]] = None) -> str:
        """The Turnstone API token. Read on demand; never stored on the object or logged."""
        value = read_secret(self.turnstone.token_env, self.turnstone.token_file, "Turnstone token", env)
        if value:
            return value
        raise ConfigError(
            f"no Turnstone token: set the environment variable {self.turnstone.token_env} "
            "or `turnstone.token_file` in the config"
        )


_TOP_KEYS = {"turnstone", "health", "state", "log", "channels", "notifications", "checks", "phraser"}


def _mapping(value: Any, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"`{where}` must be a mapping, got {type(value).__name__}")
    return value


def _number(value: Any, where: str, minimum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"`{where}` must be a number, got {value!r}")
    if value < minimum:
        raise ConfigError(f"`{where}` must be at least {minimum}, got {value!r}")
    return float(value)


def _entries(raw: Any, section: str) -> dict[str, Entry]:
    out: dict[str, Entry] = {}
    for name, body in _mapping(raw, section).items():
        body = _mapping(body, f"{section}.{name}")
        enabled = body.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ConfigError(f"`{section}.{name}.enabled` must be true or false, got {enabled!r}")
        settings = {k: v for k, v in body.items() if k != "enabled"}
        out[str(name)] = Entry(name=str(name), enabled=enabled, settings=settings)
    return out


# Keys that belong to ONE bot, never to the channel as a whole. With a `bots:` list present, one of
# these at channel level would be inherited by every bot in silence -- two bots sharing one token,
# or one person's admin id governing somebody else's bot -- so it is refused instead.
_BOT_KEYS = frozenset({
    "token_env", "token_file", "room_id", "channel_id", "group_id",
    "bot_admin_id", "admin_user_ids",
    "allowed_user_ids", "allowed_user_ids_env", "allowed_user_ids_file",
    "approval_delivery",
})

# Old name -> new name. The old one is still read, with one warning, so a file written before the
# terminology was settled (2026-11-17: a Discord "channel" is a ROOM; an "admin" is a BOT admin)
# keeps working. Downstream code only ever sees the new name.
_RENAMED = {"channel_id": "room_id", "admin_user_ids": "bot_admin_id"}


def _ids(value: Any, where: str) -> list[str]:
    """One id or a list of them, always read out as a list of strings."""
    if value is None:
        return []
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return [str(value).strip()] if str(value).strip() else []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    raise ConfigError(f"`{where}` must be an id or a list of ids, got {type(value).__name__}")


def _bot(bot_id: str, settings: dict, where: str) -> Bot:
    """One bot, with the old key names translated and its admin list normalised."""
    out = dict(settings)
    for old, new in _RENAMED.items():
        if old not in out:
            continue
        value = out.pop(old)
        if new in out:
            log.warning("configuration: %s sets both `%s` and `%s`; `%s` is used",
                        where, old, new, new)
            continue
        log.warning("configuration: %s uses `%s`, which is now called `%s`; the old name still "
                    "works for now", where, old, new)
        out[new] = value
    if "bot_admin_id" in out:
        out["bot_admin_id"] = _ids(out["bot_admin_id"], f"{where}.bot_admin_id")
    if "approval_delivery" in out:
        value = str(out["approval_delivery"]).strip().lower()
        if value not in DELIVERY_MODES:
            raise ConfigError(f"{where}.approval_delivery must be one of "
                              f"{', '.join(DELIVERY_MODES)}, not `{out['approval_delivery']}`")
        out["approval_delivery"] = value
    return Bot(bot_id=bot_id, settings=out)


def _bots(name: str, settings: dict) -> tuple[tuple[Bot, ...], dict]:
    """(the channel's bots, the settings that stay at channel level).

    No `bots:` key means a file written before H.14: the channel's own settings become one bot
    called `default`, so an existing config keeps working byte for byte.
    """
    where = f"channels.{name}"
    raw = settings.get("bots")
    if raw is None:
        # Additive on purpose: the channel keeps every setting it had, so code that still reads
        # `entry.settings` keeps working until it is moved over to the bot.
        return (_bot(DEFAULT_BOT, settings, where),), dict(settings)
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"`{where}.bots` must be a list with at least one bot in it")
    stray = sorted(set(settings) & _BOT_KEYS)
    if stray:
        raise ConfigError(
            f"`{where}` lists bots, so `{stray[0]}` cannot sit at channel level: each bot needs "
            f"its own. Move it into the bot it belongs to.")
    shared = {k: v for k, v in settings.items() if k != "bots"}
    bots: list[Bot] = []
    seen: set[str] = set()
    for index, body in enumerate(raw):
        body = _mapping(body, f"{where}.bots[{index}]")
        bot_id = str(body.get("bot_id") or "").strip()
        if not bot_id:
            raise ConfigError(f"`{where}.bots[{index}]` has no `bot_id`")
        if not valid_part(bot_id):
            raise ConfigError(f"`{where}.bots[{index}].bot_id` {bot_id!r} may hold only letters, "
                              "digits, dot, dash and underscore")
        if bot_id in seen:
            raise ConfigError(f"`{where}` has two bots called {bot_id!r}; each needs its own name")
        seen.add(bot_id)
        own = {k: v for k, v in body.items() if k != "bot_id"}
        # The channel's own settings are shared (identity_source, mention_on); the bot's win.
        bots.append(_bot(bot_id, {**shared, **own}, f"{where}.bots.{bot_id}"))
    return tuple(bots), shared


def _channels(raw: Any) -> dict[str, Entry]:
    out: dict[str, Entry] = {}
    for name, entry in _entries(raw, "channels").items():
        bots, shared = _bots(name, dict(entry.settings))
        out[name] = replace(entry, settings=shared, bots=bots)
    return out


def parse_config(raw: Any) -> Config:
    raw = _mapping(raw, "config")
    unknown = sorted(set(raw) - _TOP_KEYS)
    if unknown:
        raise ConfigError(f"unknown top-level key(s): {', '.join(unknown)}")

    ts = _mapping(raw.get("turnstone"), "turnstone")
    url = ts.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ConfigError("`turnstone.url` is required and must start with http:// or https://")
    verify = ts.get("verify_tls", True)
    if not isinstance(verify, (bool, str)):
        raise ConfigError("`turnstone.verify_tls` must be true, false or a path to a CA file")
    turnstone = TurnstoneConfig(
        url=url.rstrip("/"),
        token_env=str(ts.get("token_env", "TS_TOKEN")),
        token_file=str(ts.get("token_file", "") or ""),
        verify_tls=verify,
        poll_seconds=_number(ts.get("poll_seconds", 10), "turnstone.poll_seconds", 1),
        debounce_seconds=_number(ts.get("debounce_seconds", 2), "turnstone.debounce_seconds", 0),
        user_tokens_dir=str(ts.get("user_tokens_dir", "") or ""),
        user_token_env_prefix=str(ts.get("user_token_env_prefix", "") or ""),
    )

    hc = _mapping(raw.get("health"), "health")
    port = hc.get("port", 8787)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError(f"`health.port` must be a port number, got {port!r}")
    health = HealthConfig(host=str(hc.get("host", "0.0.0.0")), port=port)

    level = str(_mapping(raw.get("log"), "log").get("level", "INFO")).upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ConfigError(f"`log.level` must be DEBUG, INFO, WARNING or ERROR, got {level!r}")

    return Config(
        turnstone=turnstone,
        health=health,
        state_path=str(_mapping(raw.get("state"), "state").get("path", "/data/gateway.sqlite")),
        log_level=level,
        channels=_channels(raw.get("channels")),
        notifications=_entries(raw.get("notifications"), "notifications"),
        checks=_entries(raw.get("checks"), "checks"),
        phraser=_phraser(raw.get("phraser")),
    )


_PHRASER_KEYS = {"url_env", "token_env", "timeout_seconds", "min_chars", "max_input_chars",
                 "max_lines", "marker", "types"}


def _phraser(raw: Any) -> PhraserConfig:
    """The `phraser:` section. Absent means the defaults, which still do nothing until the
    environment variable holds an address."""
    section = _mapping(raw, "phraser")
    unknown = sorted(set(section) - _PHRASER_KEYS)
    if unknown:
        raise ConfigError(f"unknown key(s) under `phraser`: {', '.join(unknown)}")
    base = PhraserConfig()
    for key in ("url_env", "token_env"):
        value = section.get(key, getattr(base, key))
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"`phraser.{key}` must be the name of an environment variable")
    types = base.types
    if "types" in section:
        raw_types = _mapping(section["types"], "phraser.types")
        for name, value in raw_types.items():
            if not isinstance(value, bool):
                raise ConfigError(f"`phraser.types.{name}` must be true or false, got {value!r}")
        types = {str(name): value for name, value in raw_types.items()}
    marker = section.get("marker", base.marker)
    if not isinstance(marker, str):
        raise ConfigError("`phraser.marker` must be text (use \"\" for none)")
    return PhraserConfig(
        url_env=str(section.get("url_env", base.url_env)).strip(),
        token_env=str(section.get("token_env", base.token_env)).strip(),
        timeout_seconds=float(_number(section.get("timeout_seconds", base.timeout_seconds),
                                      "phraser.timeout_seconds", 1)),
        min_chars=int(_number(section.get("min_chars", base.min_chars), "phraser.min_chars", 0)),
        max_input_chars=int(_number(section.get("max_input_chars", base.max_input_chars),
                                    "phraser.max_input_chars", 200)),
        max_lines=int(_number(section.get("max_lines", base.max_lines), "phraser.max_lines", 1)),
        marker=marker,
        types=types,
    )


# Checks that nothing probes, but that other parts of the gateway report as they work.
PASSIVE_CHECKS = frozenset({"turnstone_console", "token_valid", "event_stream", "own_state"})


def warnings(cfg: Config, probes: frozenset[str]) -> list[str]:
    """Settings that are not wrong enough to refuse, but that would quietly do nothing."""
    out = []
    for entry in cfg.enabled("checks"):
        if entry.name not in probes and entry.name not in PASSIVE_CHECKS and not entry.name.startswith("channel_"):
            out.append(f"check `{entry.name}` is enabled but nothing measures it, so it can never alert")
    known = set(cfg.notifications)
    for entry in cfg.enabled("channels"):
        for name in entry.settings.get("mention_on") or []:
            if name not in known:
                out.append(f"channels.{entry.name}.mention_on names `{name}`, which is not a notification type")
    # A notification may name a whole channel ("telegram") or one bot ("telegram/adam").
    known_bots = {at for at, _, _ in cfg.enabled_bots()}
    for entry in cfg.enabled("notifications"):
        wanted = entry.settings.get("channels")
        if isinstance(wanted, list):
            for name in wanted:
                if name in cfg.channels or name in known_bots:
                    continue
                what = "bot" if is_address(str(name)) else "channel"
                out.append(f"notifications.{entry.name}.channels names `{name}`, "
                           f"which is not a {what} that is switched on")
    for name, on in cfg.phraser.types.items():
        if name not in known and name not in PhraserConfig().types:     # the built-in default is never a typo
            out.append(f"phraser.types names `{name}`, which is not a notification type, so it does nothing")
        elif on and name == "approval_required":
            out.append("phraser.types turns on approval_required: an approval card would then show a "
                       "summary instead of the real request, which can hide what you are approving")
    return out


def load_config(path: Union[str, Path]) -> Config:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config file {path} is not valid YAML: {exc}") from None
    return replace(parse_config(raw), path=str(path))
