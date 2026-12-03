"""Stage 6: acting on approvals. Fake Turnstone; nothing leaves the process."""
import asyncio
import json

import pytest

from turnstone_gateway import channels
from turnstone_gateway.approvals import ApprovalHandler
from turnstone_gateway.config import parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.events import Event
from turnstone_gateway.health import HealthState
from turnstone_gateway.state import State
from turnstone_gateway.turnstone import TurnstoneSource

WS, CYC = "a" * 32, "c" * 32
KEY = f"{WS}:{CYC}"
ME, OTHER = "u-alex", "u-someone-else"


def cycle(rec="review", func="bash"):
    verdict = {"recommendation": rec, "risk_level": "medium"} if rec else None
    return {"cycle_id": CYC, "call_id": "call-1", "judge_pending": False,
            "items": [{"call_id": "call-1", "func_name": func, "header": f"{func}: rm -rf build",
                       "preview": "rm -rf build", "approval_label": func, "needs_approval": True,
                       "heuristic_verdict": verdict, "judge_verdict": None}]}


def detail(cycles, owner=ME, kind="coordinator"):
    return {"persisted": {"ws_id": WS, "kind": kind, "name": "Docs Index Setup", "user_id": owner},
            "live": {"state": "attention", "pending_approval": bool(cycles), "pending_approval_details": cycles}}


class FakeClient:
    def __init__(self):
        self.detail = detail([cycle()])
        self.raise_on_detail = None

    def whoami(self):
        return {"user_id": ME, "username": "Alex"}

    def cluster_workstreams(self, **_):
        return {"workstreams": []}

    def ws_detail(self, ws_id, message_limit=20):
        if self.raise_on_detail:
            raise self.raise_on_detail
        return self.detail


def setup(reply=(200, {"status": "ok", "cycle_id": CYC})):
    cfg = parse_config({"turnstone": {"url": "http://x", "debounce_seconds": 0},
                        "channels": {"console": {"enabled": True}},
                        "notifications": {n: {"enabled": True} for n in
                                          ("approval_required", "approval_handled", "approval_reminder",
                                           "always_rule_created")}})
    built = channels.build(cfg.channels)
    core = Core(cfg, State(":memory:"), built)
    client = FakeClient()
    source = TurnstoneSource(cfg, core, HealthState(), client)
    handler = ApprovalHandler(cfg, core.state, source, "token", core)
    posted = []

    async def fake_post(ws_id, kind, cycle_id, approved, always, token):
        posted.append({"ws_id": ws_id, "kind": kind, "cycle_id": cycle_id, "approved": approved,
                       "always": always, "token": token})
        return reply if not callable(reply) else reply(len(posted))

    handler._post = fake_post
    core.approvals = handler
    return core, source, handler, client, posted, built["console/default"]


def run(core, source, body):
    async def go():
        await core.start()
        await source._whoami()
        try:
            await body()
            await source.wait_checks()
            await core.drain()
        finally:
            await core.stop()
    asyncio.run(go())


async def announce(source):
    await source.check(WS)


def test_approve_sends_the_decision_and_closes_the_message():
    core, source, handler, client, posted, console = setup()

    async def body():
        await announce(source)
        await core.drain()
        reply = await core.handle_action("discord", "508", "approve", KEY)
        assert "Approved" in reply and "bash" in reply

    run(core, source, body)
    assert posted == [{"ws_id": WS, "kind": "coordinator", "cycle_id": CYC, "approved": True, "always": False,
                       "token": "token"}]
    assert [e.type for e in console.sent] == ["approval_required"]
    assert console.updated[-1][1].text == "Approved by you from Discord."
    assert source.pending == {} and core.state.deliveries("approval_required", KEY) == {}
    last = core.state.audit_tail()[-1]
    assert last["actor"] == "discord:508" and last["action"] == "approval:approve" and "bash" in last["detail"]


def test_deny_uses_the_node_family_for_a_worker_session():
    core, source, handler, client, posted, console = setup()
    client.detail = detail([cycle()], kind="interactive")

    async def body():
        await announce(source)
        reply = await core.handle_action("telegram", "644", "deny", KEY)
        assert "Denied" in reply and "carries on" in reply

    run(core, source, body)
    assert posted[0]["kind"] == "interactive" and posted[0]["approved"] is False


def test_judge_deny_needs_a_second_tap():
    core, source, handler, client, posted, console = setup()
    client.detail = detail([cycle(rec="deny")])

    async def body():
        await announce(source)
        first = await core.handle_action("discord", "508", "approve", KEY)
        assert "recommended DENY" in first and "again" in first
        assert posted == []                                     # nothing was sent yet
        second = await core.handle_action("discord", "508", "approve", KEY)
        assert "Approved" in second

    run(core, source, body)
    assert len(posted) == 1 and posted[0]["approved"] is True


def test_deny_never_needs_confirmation_even_when_the_judge_said_deny():
    core, source, handler, client, posted, console = setup()
    client.detail = detail([cycle(rec="deny")])

    async def body():
        await announce(source)
        assert "Denied" in await core.handle_action("discord", "508", "deny", KEY)

    run(core, source, body)
    assert len(posted) == 1


def test_always_needs_confirmation_warns_about_the_lasting_rule_and_reports_it():
    core, source, handler, client, posted, console = setup()

    async def body():
        await announce(source)
        await core.drain()
        first = await core.handle_action("discord", "508", "always", KEY)
        assert "every future call" in first and "bash" in first and posted == []
        second = await core.handle_action("discord", "508", "always", KEY)
        assert "Approved (always)" in second
        await core.drain()

    run(core, source, body)
    assert posted[0]["always"] is True
    types = [e.type for e in console.sent]
    assert types == ["approval_required", "always_rule_created"]
    assert "bash" in console.sent[1].text and console.sent[1].severity == "warning"
    assert "ALWAYS RULE CREATED" in core.state.audit_tail()[-1]["detail"]


def test_always_is_refused_for_a_session_of_another_user():
    core, source, handler, client, posted, console = setup()
    client.detail = detail([cycle()], owner=OTHER)

    async def body():
        await announce(source)
        reply = await core.handle_action("discord", "508", "always", KEY)
        assert "only works on sessions started by" in reply

    run(core, source, body)
    assert posted == [] and "another user" in core.state.audit_tail()[-1]["detail"]


def test_a_cycle_that_is_gone_is_refused_and_the_message_is_closed():
    core, source, handler, client, posted, console = setup()

    async def body():
        await announce(source)
        await core.drain()
        client.detail = detail([])                              # answered in the browser meanwhile
        reply = await core.handle_action("discord", "508", "approve", KEY)
        assert "Too late" in reply and "Nothing was changed" in reply

    run(core, source, body)
    assert posted == [] and source.pending == {}
    assert "already handled" in console.updated[-1][1].text


def test_turnstone_saying_409_is_reported_as_already_handled():
    core, source, handler, client, posted, console = setup(reply=(409, {"error": "stale", "current_call_id": "zz"}))
    real_post = handler._post

    async def answered_meanwhile(*args):
        client.detail = detail([])           # really answered: Turnstone no longer shows it
        return await real_post(*args)

    handler._post = answered_meanwhile

    async def body():
        await announce(source)
        assert "Too late" in await core.handle_action("discord", "508", "approve", KEY)

    run(core, source, body)
    assert "stale (409)" in core.state.audit_tail()[-1]["detail"] and source.pending == {}


def test_other_failures_leave_everything_as_it_was():
    core, source, handler, client, posted, console = setup(reply=(503, {"error": "node unreachable"}))

    async def body():
        await announce(source)
        await core.drain()
        reply = await core.handle_action("discord", "508", "approve", KEY)
        assert "HTTP 503" in reply and "node unreachable" in reply and "Nothing was changed" in reply

    run(core, source, body)
    assert list(source.pending) == [KEY]                        # still pending: it was never answered
    assert console.updated == [] and "failed: HTTP 503" in core.state.audit_tail()[-1]["detail"]


def test_unreadable_session_decides_nothing():
    core, source, handler, client, posted, console = setup()

    async def body():
        await announce(source)
        client.raise_on_detail = RuntimeError("boom")
        reply = await core.handle_action("discord", "508", "approve", KEY)
        assert "cannot reach" in reply

    run(core, source, body)
    assert posted == [] and list(source.pending) == [KEY]


def test_double_tap_after_success_is_refused_once_the_cycle_is_gone():
    core, source, handler, client, posted, console = setup()

    async def body():
        await announce(source)
        await core.handle_action("discord", "508", "approve", KEY)
        client.detail = detail([])                              # Turnstone resolved it
        assert "Too late" in await core.handle_action("discord", "508", "approve", KEY)

    run(core, source, body)
    assert len(posted) == 1


def test_broken_or_unknown_buttons():
    core, source, handler, client, posted, console = setup()

    async def body():
        assert "Unknown button" in await core.handle_action("discord", "508", "explode", KEY)
        assert "broken" in await core.handle_action("discord", "508", "approve", "no-colon")

    run(core, source, body)
    assert posted == []


def test_without_turnstone_nothing_is_decided():
    core, source, handler, client, posted, console = setup()
    core.approvals = None
    run(core, source, lambda: asyncio.sleep(0))
    assert "no connection" in asyncio.run(core.handle_action("discord", "508", "approve", KEY))


def test_reminder_after_the_configured_time_then_not_again_until_it_passes_again():
    core, source, handler, client, posted, console = setup()
    core.cfg.notifications["approval_reminder"].settings["after_minutes"] = 15

    async def body():
        await announce(source)
        await core.drain()
        source._remind()                                        # just announced: too early
        await core.drain()
        assert [e.type for e in console.sent] == ["approval_required"]
        source.pending[KEY] -= 16 * 60
        source._remind()
        await core.drain()
        source._remind()                                        # immediately again: nothing
        await core.drain()

    run(core, source, body)
    reminders = [e for e in console.sent if e.type == "approval_reminder"]
    assert len(reminders) == 1 and "16 minutes" in reminders[0].text and reminders[0].severity == "warning"


def test_reannounce_pending_sends_the_approval_again():
    core, source, handler, client, posted, console = setup()

    async def body():
        await announce(source)
        await core.drain()
        count = await source.reannounce_pending()
        assert count == 1
        await source.wait_checks()
        await core.drain()

    run(core, source, body)
    assert [e.type for e in console.sent] == ["approval_required", "approval_required"]


def test_the_first_tap_of_a_two_tap_action_is_written_to_the_audit():
    """A tap that never arrives and a tap that was never confirmed must not look the same."""
    core, source, handler, client, posted, console = setup()

    async def body():
        await announce(source)
        await core.drain()
        first = await core.handle_action("discord", "508", "always", KEY)
        assert "every future call" in first and posted == []

    run(core, source, body)
    last = core.state.audit_tail()[-1]
    assert last["action"] == "approval:always"
    assert "first tap, waiting for the second" in last["detail"] and "bash" in last["detail"]


# v2.0 step 3: a decision is submitted as whoever pressed the button ----------------


class StubIdentity:
    def __init__(self, mapping):
        self._m = mapping

    def user_id(self, channel, chat_id):
        return self._m.get((channel, chat_id), "")


class StubTokens:
    def __init__(self, mapping, on=True):
        self._m, self._on = mapping, on

    def active(self):
        return self._on

    def for_user(self, user_id):
        return self._m.get(user_id, "")


def wired(identity, tokens):
    core, source, handler, client, posted, console = setup()
    core.identity = StubIdentity(identity)
    handler._tokens = tokens
    return core, source, handler, client, posted, console


def test_a_decision_is_submitted_under_the_token_of_whoever_pressed():
    core, source, handler, client, posted, console = wired(
        {("discord", "508"): ME}, StubTokens({ME: "adam-token"}))

    async def body():
        await announce(source)
        await core.drain()
        assert "Approved" in await core.handle_action("discord", "508", "approve", KEY)

    run(core, source, body)
    assert posted[0]["token"] == "adam-token"
    assert f"as {ME}" in core.state.audit_tail()[-1]["detail"]


def test_a_person_with_no_token_is_refused_and_nothing_is_sent():
    core, source, handler, client, posted, console = wired(
        {("discord", "508"): OTHER}, StubTokens({ME: "adam-token"}))

    async def body():
        await announce(source)
        await core.drain()
        reply = await core.handle_action("discord", "508", "approve", KEY)
        assert OTHER in reply and "Nothing was changed" in reply

    run(core, source, body)
    assert posted == []
    assert "no Turnstone token" in core.state.audit_tail()[-1]["detail"]


def test_an_unlinked_chat_account_is_refused_rather_than_answered_as_the_gateway():
    core, source, handler, client, posted, console = wired({}, StubTokens({ME: "adam-token"}))

    async def body():
        await announce(source)
        await core.drain()
        assert "do not know who you are" in await core.handle_action("discord", "508", "approve", KEY)

    run(core, source, body)
    assert posted == []


def test_single_user_mode_still_uses_the_gateways_own_token():
    core, source, handler, client, posted, console = wired(
        {("discord", "508"): ME}, StubTokens({}, on=False))

    async def body():
        await announce(source)
        await core.drain()
        await core.handle_action("discord", "508", "approve", KEY)

    run(core, source, body)
    assert posted[0]["token"] == "token"


def test_always_is_judged_against_the_pressers_user_not_the_gateways():
    """The gateway's user owns the session, but the person pressing is somebody else."""
    core, source, handler, client, posted, console = wired(
        {("discord", "508"): OTHER}, StubTokens({OTHER: "other-token"}))

    async def body():
        await announce(source)
        await core.drain()
        reply = await core.handle_action("discord", "508", "always", KEY)
        assert "your own Turnstone user" in reply

    run(core, source, body)
    assert posted == []


class StubPerson:
    def __init__(self, user_id, username):
        self.user_id, self.username = user_id, username


class StubDirectoryIdentity:
    """Like Identity: knows the whole person, not just the id."""

    def __init__(self, mapping):
        self._m = mapping

    def who(self, channel, chat_id):
        return self._m.get((channel, chat_id))

    def user_id(self, channel, chat_id):
        person = self.who(channel, chat_id)
        return person.user_id if person else ""


def test_a_token_file_may_be_named_by_the_username_instead_of_the_hex_user_id():
    """A Turnstone user id is 32 hex characters. Nobody wants that as a file name."""
    core, source, handler, client, posted, console = setup()
    core.identity = StubDirectoryIdentity({("discord", "508"): StubPerson(ME, "alex")})
    handler._tokens = StubTokens({"alex": "alexs-token"})

    async def body():
        await announce(source)
        await core.drain()
        assert "Approved" in await core.handle_action("discord", "508", "approve", KEY)

    run(core, source, body)
    assert posted[0]["token"] == "alexs-token"


def test_the_user_id_wins_when_both_names_have_a_token_file():
    core, source, handler, client, posted, console = setup()
    core.identity = StubDirectoryIdentity({("discord", "508"): StubPerson(ME, "alex")})
    handler._tokens = StubTokens({ME: "by-id", "alex": "by-name"})

    async def body():
        await announce(source)
        await core.drain()
        await core.handle_action("discord", "508", "approve", KEY)

    run(core, source, body)
    assert posted[0]["token"] == "by-id"


def test_the_refusal_names_the_person_the_way_a_human_would():
    core, source, handler, client, posted, console = setup()
    core.identity = StubDirectoryIdentity({("discord", "508"): StubPerson(OTHER, "adam")})
    handler._tokens = StubTokens({ME: "mine"})

    async def body():
        await announce(source)
        await core.drain()
        reply = await core.handle_action("discord", "508", "approve", KEY)
        assert "adam" in reply and OTHER not in reply

    run(core, source, body)
    assert posted == []
