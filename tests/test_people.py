"""v2.0 step 4: bot admins and users, seeded by the file and changed from chat."""
from turnstone_gateway.config import parse_config
from turnstone_gateway.people import ADMIN, USER, People
from turnstone_gateway.state import State

ADDR, OTHER = "telegram/default", "telegram/adam"
ALEX, ADAM, JOHN = "644", "111", "222"


def make(bots=None):
    bots = bots or [{"bot_id": "default", "bot_admin_id": [ALEX], "allowed_user_ids": [JOHN]},
                    {"bot_id": "adam", "bot_admin_id": [ADAM]}]
    cfg = parse_config({"turnstone": {"url": "http://x"},
                        "channels": {"telegram": {"enabled": True, "bots": bots}}})
    state = State(":memory:")
    return People(state, cfg), state


def test_the_file_seeds_the_roles():
    people, _ = make()
    assert people.admins(ADDR) == {ALEX}
    assert people.users(ADDR) == {JOHN}
    assert people.is_admin(ADDR, ALEX) is True
    assert people.is_admin(ADDR, JOHN) is False
    assert people.role_of(ADDR, JOHN) == USER
    assert people.source_of(ADDR, ALEX) == "config file"


def test_each_bot_has_its_own_people():
    """H.14: the admin of one bot is nobody on another."""
    people, _ = make()
    assert people.admins(OTHER) == {ADAM}
    assert people.is_admin(OTHER, ALEX) is False
    assert people.is_admin(ADDR, ADAM) is False


def test_an_admin_added_from_chat_is_an_admin_at_once_and_after_a_restart():
    people, state = make()
    said = people.add(ADDR, ADAM, ADMIN, f"{ADDR}:{ALEX}")
    assert ADAM in said and "approval" in said
    assert people.is_admin(ADDR, ADAM) is True
    # a fresh People over the same database: as if the gateway had restarted
    again, _ = People(state, people.cfg), None
    assert again.is_admin(ADDR, ADAM) is True
    assert again.source_of(ADDR, ADAM) == "chat"


def test_removing_a_seeded_admin_sticks_across_a_restart():
    """The file is read at every start, so a removal has to be recorded, not just forgotten."""
    people, state = make()
    people.add(ADDR, ADAM, ADMIN, "by")                 # so ALEX is not the last admin
    said = people.remove(ADDR, ALEX, f"{ADDR}:{ADAM}")
    assert ALEX in said and "no longer" in said
    assert people.admins(ADDR) == {ADAM}

    again = People(state, people.cfg)
    assert again.admins(ADDR) == {ADAM}, "a seeded admin came back after the restart"
    assert again.is_admin(ADDR, ALEX) is False


def test_the_last_admin_cannot_be_removed():
    """A bot with no admins can never approve again, and nobody in chat could undo it."""
    people, _ = make()
    said = people.remove(ADDR, ALEX, f"{ADDR}:{ALEX}")
    assert "only admin" in said and "Add another admin first" in said
    assert people.admins(ADDR) == {ALEX}


def test_a_user_can_be_promoted_and_an_admin_demoted():
    people, _ = make()
    people.add(ADDR, ADAM, ADMIN, "by")
    assert people.role_of(ADDR, JOHN) == USER
    people.add(ADDR, JOHN, ADMIN, "by")
    assert people.role_of(ADDR, JOHN) == ADMIN
    assert JOHN not in people.users(ADDR)                # not counted twice
    people.add(ADDR, JOHN, USER, "by")
    assert people.role_of(ADDR, JOHN) == USER


def test_a_person_in_both_config_lists_is_only_an_admin():
    people, _ = make(bots=[{"bot_id": "default", "bot_admin_id": [ALEX], "allowed_user_ids": [ALEX, JOHN]}])
    assert people.admins("telegram/default") == {ALEX}
    assert people.users("telegram/default") == {JOHN}


def test_nonsense_input_is_refused_without_touching_anything():
    people, state = make()
    assert "numeric id" in people.add(ADDR, "@adam", ADMIN, "by")
    assert "either admin or user" in people.add(ADDR, ADAM, "wizard", "by")
    assert "nothing to remove" in people.remove(ADDR, "999", "by")
    assert state.people(ADDR) == {}


def test_every_change_is_written_to_the_audit():
    people, state = make()
    people.add(ADDR, ADAM, ADMIN, f"{ADDR}:{ALEX}")
    people.remove(ADDR, JOHN, f"{ADDR}:{ALEX}")
    actions = [row["action"] for row in state.audit_tail()]
    assert "people:admin" in actions and "people:revoked" in actions


def test_describe_says_where_each_role_came_from():
    people, _ = make()
    people.add(ADDR, ADAM, ADMIN, "by")
    lines = people.describe(ADDR)
    assert any(ALEX in line and "config file" in line for line in lines)
    assert any(ADAM in line and "chat" in line for line in lines)
    assert any(JOHN in line and line.startswith("user") for line in lines)


# the two gates: who may approve, and who may change the list --------------------

import asyncio

from turnstone_gateway.approvals import ApprovalHandler
from turnstone_gateway.commands import Commands
from turnstone_gateway.health import HealthState

KEY = f"{'a' * 32}:{'c' * 32}"


class UnreachableSource:
    """Turnstone cannot be read. Anything past the role gate ends up here, which is how a test
    can tell that the gate let somebody through without needing a real Turnstone."""

    user_id = "u-alex"

    async def _call(self, *_args, **_kwargs):
        raise RuntimeError("no Turnstone in this test")


class Bus:
    def __init__(self, people):
        self.people = people
        self.identity = None

    def emit(self, _event):
        pass


def handler_for(people, state):
    core = Bus(people)
    return ApprovalHandler(people.cfg, state, UnreachableSource(), "gateway-token", core)


def test_a_user_cannot_approve_and_is_told_who_can_add_him():
    people, state = make()
    handler = handler_for(people, state)
    reply = asyncio.run(handler.handle(ADDR, JOHN, "approve", KEY))
    assert "Only an admin of this bot" in reply
    assert f"/admin add {JOHN}" in reply
    assert "refused: not an admin of this bot" in state.audit_tail()[-1]["detail"]


def test_an_admin_gets_past_the_role_gate():
    people, state = make()
    handler = handler_for(people, state)
    reply = asyncio.run(handler.handle(ADDR, ALEX, "approve", KEY))
    assert "Only an admin" not in reply
    assert "cannot reach that session" in reply          # stopped later, at Turnstone


def test_an_admin_added_from_chat_can_approve_at_once():
    people, state = make()
    handler = handler_for(people, state)
    assert "Only an admin" in asyncio.run(handler.handle(ADDR, ADAM, "approve", KEY))
    people.add(ADDR, ADAM, ADMIN, f"{ADDR}:{ALEX}")
    assert "Only an admin" not in asyncio.run(handler.handle(ADDR, ADAM, "approve", KEY))


def test_nobody_can_approve_on_a_bot_without_admins():
    """Such a bot does not start at all (see test_multibot), so this is belt and braces."""
    people, state = make(bots=[{"bot_id": "default", "allowed_user_ids": [ALEX]}])
    handler = handler_for(people, state)
    reply = asyncio.run(handler.handle("telegram/default", ALEX, "approve", KEY))
    assert "Only an admin" in reply


def commands_for(people, state):
    cmds = Commands(people.cfg, state, HealthState(), object())
    cmds.people = people
    return cmds


def run_cmd(cmds, addr, user, args):
    return asyncio.run(cmds.run(addr, user, "admin", args))


def test_a_user_cannot_add_admins():
    people, state = make()
    cmds = commands_for(people, state)
    reply = run_cmd(cmds, ADDR, JOHN, {"verb": "add", "who": ADAM})
    assert "Only an admin of this bot" in reply
    assert people.is_admin(ADDR, ADAM) is False


def test_an_admin_adds_and_removes_from_chat():
    people, state = make()
    cmds = commands_for(people, state)
    assert ADAM in run_cmd(cmds, ADDR, ALEX, {"verb": "add", "who": ADAM})
    assert people.is_admin(ADDR, ADAM) is True
    assert "no longer" in run_cmd(cmds, ADDR, ALEX, {"verb": "remove", "who": ADAM})
    assert people.is_admin(ADDR, ADAM) is False


def test_admin_on_its_own_lists_the_people_of_this_bot_only():
    people, state = make()
    cmds = commands_for(people, state)
    listing = run_cmd(cmds, ADDR, ALEX, {"verb": "", "who": ""})
    assert ALEX in listing and JOHN in listing
    assert ADAM not in listing                     # ADAM is an admin of the other bot
    assert "telegram" in listing                   # the default bot reads as the bare channel


def test_an_unknown_verb_explains_itself():
    people, state = make()
    cmds = commands_for(people, state)
    assert "/admin add" in run_cmd(cmds, ADDR, ALEX, {"verb": "promote", "who": ADAM})


def test_a_bot_admin_of_one_bot_cannot_touch_another():
    """H.14: the admin of bot A is nobody on bot B."""
    people, state = make()
    cmds = commands_for(people, state)
    reply = run_cmd(cmds, OTHER, ALEX, {"verb": "add", "who": JOHN})
    assert "Only an admin of this bot" in reply
    assert people.is_admin(OTHER, JOHN) is False
