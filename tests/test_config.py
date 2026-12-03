from pathlib import Path

import pytest

from turnstone_gateway.config import ConfigError, load_config, parse_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "config.example.yaml"
MINIMAL = {"turnstone": {"url": "http://console:8090"}}


def test_example_config_loads():
    cfg = load_config(EXAMPLE)
    assert cfg.turnstone.url == "http://console:8090"
    assert cfg.health.port == 8787
    assert cfg.notifications["approval_required"].enabled is True
    assert cfg.notifications["approval_reminder"].settings["after_minutes"] == 15
    assert cfg.channels["discord"].enabled is False
    assert "daily_summary" not in [e.name for e in cfg.enabled("notifications")]
    assert "console" in [e.name for e in cfg.enabled("channels")]


def test_defaults_for_minimal_config():
    cfg = parse_config(MINIMAL)
    assert cfg.turnstone.token_env == "TS_TOKEN"
    assert cfg.turnstone.poll_seconds == 10 and cfg.turnstone.debounce_seconds == 2
    assert cfg.health.host == "0.0.0.0" and cfg.log_level == "INFO"
    assert cfg.channels == {} and cfg.checks == {}


def test_new_entry_needs_no_code_change():
    cfg = parse_config({**MINIMAL, "notifications": {"brand_new_type": {"enabled": True, "x": 1}}})
    entry = cfg.notifications["brand_new_type"]
    assert entry.enabled and entry.settings == {"x": 1}


def test_entry_is_disabled_unless_enabled_is_set():
    cfg = parse_config({**MINIMAL, "checks": {"some_check": {}}})
    assert cfg.checks["some_check"].enabled is False


@pytest.mark.parametrize(
    "raw, fragment",
    [
        ({}, "turnstone.url"),
        ({"turnstone": {"url": "console:8090"}}, "turnstone.url"),
        ({**MINIMAL, "helth": {}}, "unknown top-level key"),
        ({**MINIMAL, "health": {"port": "abc"}}, "health.port"),
        ({**MINIMAL, "health": {"port": 70000}}, "health.port"),
        ({**MINIMAL, "log": {"level": "LOUD"}}, "log.level"),
        ({**MINIMAL, "channels": {"discord": {"enabled": "yes"}}}, "channels.discord.enabled"),
        ({**MINIMAL, "channels": ["discord"]}, "channels"),
        ({"turnstone": {"url": "http://x", "poll_seconds": 0}}, "poll_seconds"),
    ],
)
def test_bad_config_gives_clear_error(raw, fragment):
    with pytest.raises(ConfigError) as err:
        parse_config(raw)
    assert fragment in str(err.value)


def test_missing_and_invalid_files(tmp_path):
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(tmp_path / "nope.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("turnstone: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(bad)


def test_token_from_env_then_file_and_never_in_repr(tmp_path):
    token_file = tmp_path / "tok"
    token_file.write_text("file-secret\n", encoding="utf-8")
    cfg = parse_config({"turnstone": {"url": "http://x", "token_file": str(token_file)}})
    assert cfg.token({"TS_TOKEN": " env-secret "}) == "env-secret"
    assert cfg.token({}) == "file-secret"
    assert "secret" not in repr(cfg)


def test_missing_token_names_the_variable():
    cfg = parse_config({"turnstone": {"url": "http://x", "token_env": "MY_VAR"}})
    with pytest.raises(ConfigError, match="MY_VAR"):
        cfg.token({})


def test_warnings_point_out_settings_that_would_quietly_do_nothing():
    from turnstone_gateway.config import warnings

    cfg = parse_config({
        "turnstone": {"url": "http://x"},
        "channels": {"console": {"enabled": True, "mention_on": ["job_finished", "typo_here"]}},
        "notifications": {"job_finished": {"enabled": True, "channels": ["console", "pager"]}},
        "checks": {"turnstone_console": {"enabled": True},        # reported by the gateway itself
                   "cluster_nodes": {"enabled": True},            # has a probe
                   "invented_check": {"enabled": True},           # nothing measures it
                   "another_one": {"enabled": False}},            # off: no warning
    })
    found = warnings(cfg, frozenset({"cluster_nodes"}))
    assert any("`invented_check` is enabled but nothing measures it" in w for w in found)
    assert any("`typo_here`" in w for w in found)
    assert any("`pager`" in w for w in found)
    assert len(found) == 3
    assert warnings(parse_config({"turnstone": {"url": "http://x"}}), frozenset()) == []


def test_a_secret_comes_from_the_variable_or_else_from_a_file(tmp_path, monkeypatch):
    from turnstone_gateway.config import read_secret

    secret_file = tmp_path / "tok"
    secret_file.write_text("  from-the-file\n", encoding="utf-8")
    monkeypatch.setenv("TG_TEST_SECRET", " from-the-variable ")
    assert read_secret("TG_TEST_SECRET", str(secret_file), "test") == "from-the-variable"
    monkeypatch.delenv("TG_TEST_SECRET")
    assert read_secret("TG_TEST_SECRET", str(secret_file), "test") == "from-the-file"
    assert read_secret("TG_TEST_SECRET", str(tmp_path / "missing"), "test") == ""
    assert read_secret("TG_TEST_SECRET", "", "test") == ""
    unreadable = tmp_path / "locked"
    unreadable.write_text("x", encoding="utf-8")
    unreadable.chmod(0o000)
    try:
        with pytest.raises(ConfigError, match="cannot read the test file"):
            read_secret("TG_TEST_SECRET", str(unreadable), "test")
    finally:
        unreadable.chmod(0o600)
