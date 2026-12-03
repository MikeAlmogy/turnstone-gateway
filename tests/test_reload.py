"""v2.0 step 6: /reload and /config. By command, never automatic."""
import asyncio
import logging

import pytest

from turnstone_gateway import reload as rl
from turnstone_gateway.commands import Commands, parse_text_command
from turnstone_gateway.config import load_config, parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.health import HealthState
from turnstone_gateway.people import ADMIN, People
from turnstone_gateway.state import State

ADDR = "telegram/default"
ALEX, JOHN, ADAM = "644", "222", "111"

BASE = """
turnstone:
  url: http://turnstone:8080
log:
  level: INFO
channels:
  telegram:
    enabled: true
    bots:
      - bot_id: default
        token_env: TELEGRAM_TOKEN
        bot_admin_id: ["644"]
        allowed_user_ids: ["222"]
notifications:
  approval_required: { enabled: true }
  job_finished: { enabled: true }
checks:
  turnstone_console: { enabled: true, every_seconds: 60 }
"""


def written(tmp_path, text=BASE, name="config.yaml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def cfg_from(text):
    import yaml
    return parse_config(yaml.safe_load(text))


# what can and cannot change while it runs -----------------------------------------
def test_the_path_is_remembered_so_reload_can_read_the_file_again(tmp_path):
    path = written(tmp_path)
    assert load_config(path).path == path


def test_nothing_different_is_reported_as_nothing_different():
    cfg = cfg_from(BASE)
    assert rl.compare(cfg, cfg) == ([], [])


def test_the_log_level_takes_effect_now():
    live, later = rl.compare(cfg_from(BASE), cfg_from(BASE.replace("level: INFO", "level: DEBUG")))
    assert any("DEBUG" in line for line in live) and later == []


def test_notifications_take_effect_now():
    off = BASE.replace("job_finished: { enabled: true }", "job_finished: { enabled: false }")
    live, later = rl.compare(cfg_from(BASE), cfg_from(off))
    assert live == ["notification `job_finished` changed"] and later == []

    gone = BASE.replace("  job_finished: { enabled: true }\n", "")
    live, _ = rl.compare(cfg_from(BASE), cfg_from(gone))
    assert live == ["notification `job_finished` was removed"]


def test_checks_take_effect_now_because_the_watchdog_is_restarted():
    slower = BASE.replace("every_seconds: 60", "every_seconds: 120")
    live, later = rl.compare(cfg_from(BASE), cfg_from(slower))
    assert live == ["check `turnstone_console` changed"] and later == []


def test_the_turnstone_url_needs_a_restart():
    other = BASE.replace("http://turnstone:8080", "http://elsewhere:8080")
    live, later = rl.compare(cfg_from(BASE), cfg_from(other))
    assert live == [] and any("Turnstone url" in line for line in later)


def test_the_state_file_and_the_health_port_need_a_restart():
    moved = BASE + "state:\n  path: /data/other.sqlite3\nhealth:\n  port: 9999\n"
    _live, later = rl.compare(cfg_from(BASE), cfg_from(moved))
    assert any("state file" in line for line in later)
    assert any("health server" in line for line in later)


def test_adding_or_removing_a_bot_needs_a_restart():
    two = BASE.replace('        allowed_user_ids: ["222"]\n',
                        '        allowed_user_ids: ["222"]\n'
                        '      - bot_id: adam\n'
                        '        token_env: TELEGRAM_TOKEN_ADAM\n'
                        '        bot_admin_id: ["111"]\n')
    live, later = rl.compare(cfg_from(BASE), cfg_from(two))
    assert live == [] and later == ["bot `telegram/adam` was added; it has no connection yet"]
    live, later = rl.compare(cfg_from(two), cfg_from(BASE))
    assert later == ["bot `telegram/adam` was removed; it is still connected"]


def test_the_three_live_bot_keys_take_effect_now():
    for key, before, after in (("bot_admin_id", '["644"]', '["644", "111"]'),
                               ("allowed_user_ids", '["222"]', '["222", "111"]')):
        changed = BASE.replace(f"{key}: {before}", f"{key}: {after}")
        live, later = rl.compare(cfg_from(BASE), cfg_from(changed))
        assert live == [f"`{key}` of telegram"] and later == [], key
    added = BASE.replace('        allowed_user_ids: ["222"]',
                         '        allowed_user_ids: ["222"]\n        approval_delivery: direct')
    live, later = rl.compare(cfg_from(BASE), cfg_from(added))
    assert live == ["`approval_delivery` of telegram"] and later == []


def test_every_other_bot_key_needs_a_restart():
    """A token, a room id and an allowlist variable are all read when the bot connects."""
    for key, value in (("token_env", "OTHER_TOKEN"), ("token_file", "/run/secrets/other"),
                       ("allowed_user_ids_env", "OTHER_IDS")):
        changed = BASE.replace("        token_env: TELEGRAM_TOKEN",
                               f"        token_env: TELEGRAM_TOKEN\n        {key}: {value}")
        live, later = rl.compare(cfg_from(BASE), cfg_from(changed))
        assert live == [], key
        assert later == [f"`{key}` of telegram changed; that one is read when the bot connects"], key


# the reloader itself --------------------------------------------------------------
class FakeWatchdog:
    def __init__(self, cfg=None):
        self.cfg, self.stops, self.starts, self.fail = cfg, 0, 0, None

    async def stop(self):
        self.stops += 1

    async def start(self):
        if self.fail:
            raise self.fail
        self.starts += 1


class FakeSource:
    def __init__(self, cfg):
        self.cfg, self.silence = cfg, 15.0


def gateway(tmp_path, text=BASE):
    path = written(tmp_path, text)
    cfg = load_config(path)
    state = State(":memory:")
    core = Core(cfg, state, {})
    core.people = People(state, cfg)
    core.commands = Commands(cfg, state, HealthState(), None, None, token="t")
    core.commands.people = core.people
    source, dog = FakeSource(cfg), FakeWatchdog(cfg)
    core.commands.reloader = rl.Reloader(path, core, source, dog)
    return core, source, dog, path


def test_a_file_that_does_not_parse_changes_nothing(tmp_path):
    core, source, dog, path = gateway(tmp_path)
    before = core.cfg
    open(path, "w", encoding="utf-8").write("turnstone:\n  url: [unclosed\n")
    said = asyncio.run(core.commands.reloader.run(f"{ADDR}:{ALEX}"))
    assert "Nothing changed" in said
    assert core.cfg is before and source.cfg is before
    assert dog.stops == 0 and dog.starts == 0
    assert core.state.audit_tail() == []


def test_a_missing_file_changes_nothing(tmp_path):
    core, _source, _dog, path = gateway(tmp_path)
    before = core.cfg
    import os
    os.remove(path)
    said = asyncio.run(core.commands.reloader.run("x"))
    assert "Nothing changed" in said and core.cfg is before


def test_a_good_file_is_handed_to_everything_that_reads_it_live(tmp_path):
    core, source, dog, path = gateway(tmp_path)
    before = core.cfg
    open(path, "w", encoding="utf-8").write(BASE.replace("level: INFO", "level: WARNING"))
    said = asyncio.run(core.commands.reloader.run(f"{ADDR}:{ALEX}"))
    assert "WARNING" in said
    for holder in (core, core.people, core.commands, source):
        assert holder.cfg is not before
        assert holder.cfg.log_level == "WARNING"
    assert dog.stops == 1 and dog.starts == 1
    logging.getLogger().setLevel(logging.INFO)          # put the test runner's level back


def test_an_admin_added_to_the_file_may_approve_straight_after_a_reload(tmp_path):
    """The point of the whole step: a change to the file that does not need a restart."""
    core, _source, _dog, path = gateway(tmp_path)
    assert core.people.is_admin(ADDR, ADAM) is False
    open(path, "w", encoding="utf-8").write(BASE.replace('bot_admin_id: ["644"]',
                                                         'bot_admin_id: ["644", "111"]'))
    said = asyncio.run(core.commands.reloader.run(f"{ADDR}:{ALEX}"))
    assert "bot_admin_id" in said
    assert core.people.is_admin(ADDR, ADAM) is True


def test_the_reload_is_audited(tmp_path):
    core, _source, _dog, _path = gateway(tmp_path)
    asyncio.run(core.commands.reloader.run(f"{ADDR}:{ALEX}"))
    row = core.state.audit_tail()[-1]
    assert row["action"] == "reload" and row["actor"] == f"{ADDR}:{ALEX}"


def test_a_watchdog_that_does_not_come_back_is_reported_not_hidden(tmp_path):
    core, _source, dog, _path = gateway(tmp_path)
    dog.fail = RuntimeError("boom")
    said = asyncio.run(core.commands.reloader.run("x"))
    assert "watchdog did not restart" in said and "restart the container" in said


def test_a_reload_with_no_turnstone_source_still_works(tmp_path):
    """Turnstone may be unreachable at startup, in which case there is no source to hand it to."""
    core, _source, _dog, path = gateway(tmp_path)
    core.commands.reloader.source = None
    said = asyncio.run(core.commands.reloader.run("x"))
    assert "Config re-read" in said


# the two commands -----------------------------------------------------------------
def ask(core, name, user=ALEX):
    return asyncio.run(core.commands.run(ADDR, user, name, {}))


def test_only_an_admin_may_reload_or_see_the_config(tmp_path):
    core, _source, dog, _path = gateway(tmp_path)
    assert "Only an admin" in ask(core, "reload", user=JOHN)
    assert "Only an admin" in ask(core, "config", user=JOHN)
    assert dog.stops == 0                                  # refused before anything happened


def test_an_admin_gets_the_config_without_any_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_TOKEN", "123:super-secret-token")
    core, _source, _dog, path = gateway(tmp_path)
    said = ask(core, "config")
    assert "super-secret-token" not in said
    assert "TELEGRAM_TOKEN" in said or "telegram/default" in said
    assert "http://turnstone:8080" in said
    assert path in said


def test_the_config_says_which_bots_are_running_and_which_are_not(tmp_path):
    core, _source, _dog, _path = gateway(tmp_path)
    assert "NOT running" in ask(core, "config")            # nothing was started in this test
    core.channels[ADDR] = object()
    assert "running" in ask(core, "config") and "1 admin(s)" in ask(core, "config")


def test_the_config_says_why_a_bot_did_not_start(tmp_path):
    core, _source, _dog, _path = gateway(tmp_path)
    core.failed[ADDR] = "no token"
    assert "did not start: no token" in ask(core, "config")


def test_the_config_names_the_approval_mode_of_each_bot(tmp_path):
    core, _source, _dog, _path = gateway(
        tmp_path, BASE.replace('        allowed_user_ids: ["222"]',
                               '        allowed_user_ids: ["222"]\n        approval_delivery: direct'))
    assert "approvals: direct" in ask(core, "config")


def test_reload_through_the_command_reports_and_is_audited(tmp_path):
    core, _source, dog, _path = gateway(tmp_path)
    said = ask(core, "reload")
    assert "Config re-read" in said and dog.starts == 1
    actions = [row["action"] for row in core.state.audit_tail()]
    assert "reload" in actions and "command:reload" in actions


def test_without_a_reloader_the_command_says_so_instead_of_failing(tmp_path):
    core, _source, _dog, _path = gateway(tmp_path)
    core.commands.reloader = None
    assert "not available" in ask(core, "reload")


def test_both_are_parsed_and_offered_in_both_help_texts(tmp_path):
    assert parse_text_command("/reload") == ("reload", {})
    assert parse_text_command("/config") == ("config", {})
    core, _source, _dog, _path = gateway(tmp_path)
    for channel in ("telegram/default", "discord/default"):
        said = asyncio.run(core.commands.run(channel, ALEX, "help", {}))
        assert "/reload" in said and "/config" in said
