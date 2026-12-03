"""Entry point: load the config, open the state, start channels, core and /health, wait for a stop signal."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from . import __version__, channels
from .approvals import ApprovalHandler
from .commands import Commands
from .config import ConfigError, load_config, warnings as config_warnings
from .core import Core
from .directory import Directory
from .events import Event
from .health import HealthServer, HealthState
from .identity import Identity
from .logsetup import setup_logging
from .mute import Mute
from .people import People
from .phraser import Phraser
from .reload import Reloader
from .state import State, StateError
from .tokens import TokenStore
from .turnstone import TurnstoneSource, build_client
from .watchdog import Watchdog, known_probes

log = logging.getLogger("turnstone_gateway")


async def run(config_path: str) -> None:
    cfg = load_config(config_path)
    setup_logging(cfg.log_level)
    log.info(
        "gateway starting",
        extra={
            "version": __version__,
            "turnstone_url": cfg.turnstone.url,
            "bots": [at for at, _, _ in cfg.enabled_bots()],
            "notifications": [e.name for e in cfg.enabled("notifications")],
            "checks": [e.name for e in cfg.enabled("checks")],
        },
    )
    for problem in config_warnings(cfg, frozenset(known_probes())):
        log.warning("configuration: %s", problem)
    health = HealthState()
    state = State(cfg.state_path)
    health.report("own_state", state.ping(), cfg.state_path)
    moved = state.migrate_addresses()
    if moved:
        log.info("delivery rows written before bots existed were moved to <channel>/default",
                 extra={"rows": moved})
    core = Core(cfg, state, channels.build(cfg.channels))
    core.mute = Mute(state, core)
    core.mute.drop_legacy()   # mutes from before per-channel muting cannot be described or undone
    core.people = People(state, cfg)
    core.phraser = Phraser(cfg)
    log.info("phraser: %s", core.phraser.status())
    health.report("phraser", True, core.phraser.status())   # information only: it never makes the gateway "degraded"
    await core.start()
    for at, _entry, _bot in cfg.enabled_bots():
        started = at in core.channels
        health.report(f"channel_{at}", started,
                      "started" if started else core.failed.get(at, "failed to start, see the log"))
    for at, why in core.failed.items():
        # Tell the bots that DID start, so a dead bot is not discovered by its silence.
        core.emit(Event(type="gateway_problem", severity="warning", source="gateway",
                        title=f"Bot did not start: {at}", text=why))
    server = HealthServer(health, cfg.health.host, cfg.health.port)
    await server.start()

    source = None
    watchdog = None
    directory = None
    core.identity = Identity(None)   # knows nobody until the directory is read
    try:
        token = cfg.token()
        source = TurnstoneSource(cfg, core, health, build_client(cfg, token), token=token)
        await source.start()
        log.info("watching Turnstone", extra={"url": cfg.turnstone.url, "user_id": source.user_id})
        core.commands = Commands(cfg, state, health, build_client(cfg, token, allow_write=True), source, token)
        tokens = TokenStore(cfg)
        core.approvals = ApprovalHandler(cfg, state, source, token, core, tokens)
        if not tokens.active():
            health.report("user_tokens", True, "single-user: decisions are submitted as the gateway's own user")
        else:
            provisioned = tokens.provisioned()       # not core.people: these are Turnstone tokens
            health.report("user_tokens", bool(provisioned),
                          f"{len(provisioned)} provisioned: {', '.join(provisioned)}" if provisioned
                          else "per-user tokens are on but nobody is provisioned, so no tap can be answered")
        directory = Directory(cfg, token)
        await directory.start()
        core.identity = Identity(directory)
        health.report("directory", directory.loaded(),
                      f"{directory.count()} linked chat accounts" if directory.loaded()
                      else directory.last_error or "not read yet")
        core.on_unmute = source.reannounce_pending
        core.commands.mute = core.mute
        core.commands.people = core.people
        watchdog = Watchdog(cfg, state, health, core, source)
        await watchdog.start()
        # Last, so it can hand the new config to everything above when /reload is used.
        core.commands.reloader = Reloader(config_path, core, source, watchdog)
        try:
            await core.commands.catalog()
        except Exception as exc:
            log.warning("agent types / models could not be read yet", extra={"error": type(exc).__name__})
    except ConfigError as exc:
        # No token yet: keep running so /health can say what is missing.
        health.report("token_valid", False, "no token configured")
        log.warning("Turnstone is NOT being watched: %s", exc)
    except Exception as exc:
        health.report("turnstone_console", False, f"{type(exc).__name__}: {exc}"[:120])
        log.error("Turnstone is NOT being watched: %s", exc)
        source = None

    core.emit(
        Event(
            type="gateway_started",
            title="Gateway started",
            text=f"Turnstone Gateway {__version__} started. Events that happened while it was down were not reported.",
            source="gateway",
        )
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    await stop.wait()
    log.info("gateway stopping")
    # Order matters: stop taking new input, let what is already queued go out, then close everything.
    if watchdog is not None:
        await watchdog.stop()
    if source is not None:
        await source.stop()
    if directory is not None:
        await directory.stop()
    await server.stop()
    try:
        await asyncio.wait_for(core.drain(), timeout=10)
    except asyncio.TimeoutError:
        log.warning("some notifications could not be delivered before shutting down")
    await core.stop()
    state.close()
    log.info("gateway stopped")


def main() -> None:
    setup_logging("INFO")
    path = os.environ.get("TG_CONFIG", "/config/config.yaml")
    try:
        asyncio.run(run(path))
    except (ConfigError, StateError) as exc:
        log.error("cannot start: %s", exc)
        sys.exit(2)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
