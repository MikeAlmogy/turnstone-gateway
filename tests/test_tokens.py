"""v2.0 step 3: per-user Turnstone tokens. Nothing here touches the network."""
from turnstone_gateway.config import parse_config
from turnstone_gateway.tokens import TokenStore


def cfg_with(**turnstone):
    base = {"url": "http://x"}
    base.update(turnstone)
    return parse_config({"turnstone": base})


def test_without_configuration_the_store_is_inactive():
    store = TokenStore(cfg_with())
    assert store.active() is False
    assert store.for_user("adam") == ""
    assert store.provisioned() == [] and store.count() == 0


def test_a_token_is_read_from_the_file_named_after_the_user(tmp_path):
    (tmp_path / "adam").write_text("adam-secret\n", encoding="utf-8")
    store = TokenStore(cfg_with(user_tokens_dir=str(tmp_path)))
    assert store.active() is True
    assert store.for_user("adam") == "adam-secret"
    assert store.knows("adam") is True


def test_a_person_without_a_file_has_no_token(tmp_path):
    store = TokenStore(cfg_with(user_tokens_dir=str(tmp_path)))
    assert store.for_user("john") == ""
    assert store.knows("john") is False


def test_a_user_id_can_never_escape_the_tokens_directory(tmp_path):
    """A user id becomes a file name, so it is the one place a bad id could read anything."""
    (tmp_path.parent / "elsewhere").write_text("not yours", encoding="utf-8")
    store = TokenStore(cfg_with(user_tokens_dir=str(tmp_path)))
    for nasty in ("../elsewhere", "/etc/passwd", "a/b", "", ".", "..", "adam;rm"):
        assert store.for_user(nasty) == "", nasty


def test_the_environment_wins_over_the_file(tmp_path):
    (tmp_path / "adam").write_text("from-file", encoding="utf-8")
    store = TokenStore(cfg_with(user_tokens_dir=str(tmp_path), user_token_env_prefix="TS_TOKEN_"),
                       env={"TS_TOKEN_ADAM": "from-env"})
    assert store.for_user("adam") == "from-env"


def test_a_prefix_alone_is_enough_to_turn_per_user_tokens_on():
    store = TokenStore(cfg_with(user_token_env_prefix="TS_TOKEN_"), env={"TS_TOKEN_ADAM": "x"})
    assert store.active() is True
    assert store.for_user("adam") == "x"


def test_dots_and_dashes_become_underscores_in_the_environment_name():
    store = TokenStore(cfg_with(user_token_env_prefix="TS_TOKEN_"), env={"TS_TOKEN_ADAM_B": "x"})
    assert store.for_user("adam-b") == "x"
    assert store.for_user("adam.b") == "x"


def test_provisioned_lists_people_and_never_tokens(tmp_path):
    (tmp_path / "alex").write_text("m", encoding="utf-8")
    (tmp_path / "adam").write_text("l", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    store = TokenStore(cfg_with(user_tokens_dir=str(tmp_path)))
    assert store.provisioned() == ["adam", "alex"]
    assert store.count() == 2


def test_a_missing_tokens_directory_is_not_a_crash(tmp_path):
    store = TokenStore(cfg_with(user_tokens_dir=str(tmp_path / "nope")))
    assert store.active() is True
    assert store.provisioned() == []
    assert store.for_user("adam") == ""


def test_a_directory_where_a_token_file_should_be_reads_as_no_token(tmp_path):
    (tmp_path / "adam").mkdir()
    store = TokenStore(cfg_with(user_tokens_dir=str(tmp_path)))
    assert store.for_user("adam") == ""
