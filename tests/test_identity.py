"""Who may talk to the bot: the allowlist, Turnstone's links, or either."""

from turnstone_gateway.directory import Person
from turnstone_gateway.identity import Identity

ALEX = Person(user_id="2eb53c5f", username="alex", display_name="Alex Example")


class FakeDirectory:
    def __init__(self, links=None, loaded=True):
        self.links = links or {}
        self._loaded = loaded

    def user_for(self, channel, chat_id):
        return self.links.get((channel, str(chat_id)))

    def knows(self, channel, chat_id):
        return self.user_for(channel, chat_id) is not None


LINKED = FakeDirectory({("telegram", "100000001"): ALEX, ("discord", "200000000000000001"): ALEX})
EMPTY = FakeDirectory({}, loaded=False)


def test_allowlist_only_ignores_the_directory():
    me = Identity(LINKED)
    assert me.may_use("telegram", "100000001", on_allowlist=False, source="allowlist") is False
    assert me.may_use("telegram", "999", on_allowlist=True, source="allowlist") is True


def test_directory_only_ignores_the_allowlist():
    me = Identity(LINKED)
    assert me.may_use("telegram", "100000001", on_allowlist=False, source="directory") is True
    assert me.may_use("telegram", "999", on_allowlist=True, source="directory") is False


def test_both_lets_either_source_answer_yes():
    me = Identity(LINKED)
    assert me.may_use("telegram", "100000001", on_allowlist=False, source="both") is True
    assert me.may_use("telegram", "999", on_allowlist=True, source="both") is True
    assert me.may_use("telegram", "999", on_allowlist=False, source="both") is False


def test_both_is_the_default_so_turning_the_directory_on_locks_nobody_out():
    me = Identity(LINKED)
    assert me.may_use("telegram", "999", on_allowlist=True) is True


def test_a_directory_that_could_not_be_read_lets_nobody_in_under_directory():
    """Fail closed: a guard that cannot check its list does not wave people through."""
    me = Identity(EMPTY)
    assert me.may_use("telegram", "100000001", on_allowlist=False, source="directory") is False
    assert me.may_use("telegram", "100000001", on_allowlist=True, source="both") is True


def test_no_directory_at_all_falls_back_to_the_allowlist():
    me = Identity(None)
    assert me.may_use("discord", "200000000000000001", on_allowlist=True, source="directory") is False
    assert me.may_use("discord", "200000000000000001", on_allowlist=True, source="both") is True


def test_an_unknown_source_is_treated_as_both_rather_than_locking_everyone_out():
    me = Identity(LINKED)
    assert me.may_use("telegram", "999", on_allowlist=True, source="nonsense") is True


def test_the_audit_label_prefers_the_turnstone_name():
    me = Identity(LINKED)
    assert me.label("telegram", "100000001") == "alex (100000001)"
    assert me.label("telegram", "999") == "999"


def test_the_turnstone_user_id_is_available_for_per_user_tokens():
    me = Identity(LINKED)
    assert me.user_id("discord", "200000000000000001") == "2eb53c5f"
    assert me.user_id("discord", "999") == ""
