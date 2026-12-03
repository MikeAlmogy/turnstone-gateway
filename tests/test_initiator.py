"""2026-11-19 bug: 'Always approve' on a run somebody else started.

Turnstone allows Approve + Always only to the principal who started the run, not to the session
owner. A peer gets HTTP 409. The gateway read every 409 as "already answered", deleted the card,
and the next poll posted the same request again, every 20 seconds.
"""
from turnstone_gateway.turnstone import initiator_of

from test_approvals import CYC, KEY, ME, OTHER, cycle, detail, run, setup


def started_by(who):
    c = cycle()
    c["items"][0]["judge_verdict"] = {"recommendation": "approve", "risk_level": "low",
                                      "execution_principal_id": who}
    return c


def test_initiator_is_read_from_the_cycle_or_its_verdicts():
    assert initiator_of(cycle()) == ""
    assert initiator_of(started_by(OTHER)) == OTHER
    assert initiator_of({"execution_principal_id": " x ", "items": []}) == "x"
    c = cycle()
    c["items"][0]["_principal_id"] = "y"
    assert initiator_of(c) == "y"


def test_no_always_button_when_someone_else_started_the_run():
    core, source, handler, client, posted, console = setup()
    client.detail = detail([started_by(OTHER)], owner=ME)

    async def body():
        await source.check(client.detail["persisted"]["ws_id"])

    run(core, source, body)
    sent = console.sent[0]
    assert [a.id for a in sent.actions] == ["approve", "deny"]
    assert "started by someone else" in sent.text


def test_always_button_stays_for_your_own_run():
    core, source, handler, client, posted, console = setup()
    client.detail = detail([started_by(ME)], owner=ME)

    async def body():
        await source.check(client.detail["persisted"]["ws_id"])

    run(core, source, body)
    assert "always" in [a.id for a in console.sent[0].actions]


def test_always_on_someone_elses_run_is_refused_at_the_first_tap():
    core, source, handler, client, posted, console = setup()
    client.detail = detail([started_by(OTHER)], owner=ME)

    async def body():
        await source.check(client.detail["persisted"]["ws_id"])
        reply = await core.handle_action("telegram", "644", "always", KEY)
        assert "only to whoever started" in reply and "still waiting" in reply

    run(core, source, body)
    assert posted == [] and KEY in source.pending               # nothing sent, card kept


def test_a_409_on_a_request_still_waiting_keeps_the_card():
    # The initiator is unknown in advance (no verdict yet), so the taps go through and
    # Turnstone answers 409. The request is still pending: the card must NOT be closed.
    core, source, handler, client, posted, console = setup(
        reply=(409, {"error": "A peer may approve or reject this action, but only the initiating "
                              "principal may add feedback or choose Approve + Always"}))

    async def body():
        await source.check(client.detail["persisted"]["ws_id"])
        await core.handle_action("telegram", "644", "always", KEY)             # first tap
        reply = await core.handle_action("telegram", "644", "always", KEY)     # second tap
        assert "only to whoever started" in reply and "Too late" not in reply

    run(core, source, body)
    assert len(posted) == 1 and KEY in source.pending
    assert [e.type for e in console.sent] == ["approval_required"]            # posted once
    assert not any(e.type == "approval_handled" for _, e in console.updated)
    assert "409 while still pending" in core.state.audit_tail()[-1]["detail"]


def test_a_409_on_a_plain_approve_that_still_waits_says_so():
    core, source, handler, client, posted, console = setup(reply=(409, {"error": "conflict"}))

    async def body():
        await source.check(client.detail["persisted"]["ws_id"])
        reply = await core.handle_action("telegram", "644", "approve", KEY)
        assert "still waiting" in reply and "conflict" in reply

    run(core, source, body)
    assert KEY in source.pending
