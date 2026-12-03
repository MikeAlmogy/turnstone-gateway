"""v2.0: condensing long notifications through a PhraserAI service. No network: httpx.MockTransport."""
import asyncio
import json
import logging

import httpx
import pytest

from turnstone_gateway import reload as rl
from turnstone_gateway.config import ConfigError, parse_config, warnings
from turnstone_gateway.core import Core
from turnstone_gateway.events import Event
from turnstone_gateway.phraser import Phraser, _shrink
from turnstone_gateway.state import State

URL = "http://phraser:8080/summarize"
LONG = "This job did a lot. " * 40            # 800 characters


def cfg_of(phraser=None, extra_notifications=None):
    raw = {"turnstone": {"url": "http://x"},
           "channels": {"console": {"enabled": True}},
           "notifications": {n: {"enabled": True} for n in
                             ("job_finished", "job_failed", "approval_required", "session_stuck",
                              *(extra_notifications or ()))}}
    if phraser is not None:
        raw["phraser"] = phraser
    return parse_config(raw)


class Service:
    """A fake PhraserAI. `answer` is what it says; `calls` records every request it received."""

    def __init__(self, answer=None, status=200, raises=None):
        self.answer, self.status, self.raises, self.calls = answer, status, raises, []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request):
        self.calls.append({"json": json.loads(request.content), "auth": request.headers.get("authorization", "")})
        if self.raises:
            raise self.raises
        body = {"summary": "Done. Two things wait on you."} if self.answer is None else self.answer
        return httpx.Response(self.status, json=body)


def make(service=None, env=None, phraser=None):
    service = service or Service()
    env = {"PHRASER_URL": URL} if env is None else env
    return Phraser(cfg_of(phraser), env=env, transport=service.transport), service


def event(text=LONG, type="job_finished"):
    return Event(type=type, text=text, title="Docs Index Setup", key="k1", source="ws1")


def condense(phraser, ev):
    return asyncio.run(phraser.condense(ev))


# off unless configured -------------------------------------------------------------
@pytest.mark.parametrize("env", [{}, {"PHRASER_URL": ""}, {"PHRASER_URL": "   "}])
def test_it_does_nothing_when_the_address_is_empty_or_missing(env):
    ph, service = make(env=env)
    assert ph.enabled() is False and ph.wants(event()) is False
    assert "off" in ph.status() and "PHRASER_URL" in ph.status()
    assert condense(ph, event()) == event() or condense(ph, event()).text == LONG
    assert service.calls == []


def test_an_address_that_is_not_http_is_treated_as_off_and_said_so():
    ph, service = make(env={"PHRASER_URL": "phraser:8080"})
    assert ph.enabled() is False
    assert "not an http" in ph.status()
    assert ph.wants(event()) is False and service.calls == []


def test_the_environment_variable_name_is_configurable():
    ph, _ = make(env={"MY_PHRASER": URL}, phraser={"url_env": "MY_PHRASER"})
    assert ph.enabled() is True
    ph, _ = make(env={"PHRASER_URL": URL}, phraser={"url_env": "MY_PHRASER"})
    assert ph.enabled() is False


# which messages --------------------------------------------------------------------
def test_by_default_only_job_finished_is_condensed():
    ph, _ = make()
    assert ph.wants(event(type="job_finished")) is True
    for other in ("job_failed", "approval_required", "session_stuck"):
        assert ph.wants(event(type=other)) is False, other


def test_the_list_decides_each_type_yes_or_no():
    ph, _ = make(phraser={"types": {"job_finished": False, "job_failed": True}})
    assert ph.wants(event(type="job_finished")) is False        # listed as no
    assert ph.wants(event(type="job_failed")) is True
    assert ph.wants(event(type="session_stuck")) is False       # not listed: not condensed


def test_short_messages_are_left_alone():
    ph, _ = make()
    assert ph.wants(event(text="short")) is False
    ph, _ = make(phraser={"min_chars": 10})
    assert ph.wants(event(text="x" * 10)) is True and ph.wants(event(text="x" * 9)) is False


def test_an_empty_message_is_never_sent_anywhere():
    ph, service = make()
    assert ph.wants(event(text="")) is False and service.calls == []


# the call --------------------------------------------------------------------------
def test_a_good_answer_replaces_the_text_and_keeps_everything_else():
    ph, service = make()
    out = condense(ph, event())
    assert out.text == "Done. Two things wait on you.\n(summary)"
    assert (out.type, out.title, out.key, out.source) == ("job_finished", "Docs Index Setup", "k1", "ws1")
    assert service.calls[0]["json"] == {"text": LONG, "max_lines": 4}
    assert service.calls[0]["auth"] == ""                        # no token configured, none sent


def test_the_marker_can_be_changed_or_removed():
    ph, _ = make(phraser={"marker": "[condensed]"})
    assert condense(ph, event()).text.endswith("\n[condensed]")
    ph, _ = make(phraser={"marker": ""})
    assert condense(ph, event()).text == "Done. Two things wait on you."


def test_max_lines_is_what_the_service_is_asked_for():
    ph, service = make(phraser={"max_lines": 2})
    condense(ph, event())
    assert service.calls[0]["json"]["max_lines"] == 2


def test_the_token_is_sent_as_a_bearer_header_when_set():
    ph, service = make(env={"PHRASER_URL": URL, "PHRASER_TOKEN": "s3cret-value"})
    condense(ph, event())
    assert service.calls[0]["auth"] == "Bearer s3cret-value"


def test_long_input_keeps_its_start_and_more_of_its_end():
    ph, service = make(phraser={"max_input_chars": 300})
    text = "START " + "x" * 2000 + " THE-CONCLUSION"
    condense(ph, event(text=text))
    sent = service.calls[0]["json"]["text"]
    assert len(sent) <= 300 and sent.startswith("START") and sent.endswith("THE-CONCLUSION")
    assert "[...]" in sent


def test_shrink_leaves_short_text_alone():
    assert _shrink("abc", 300) == "abc"


# never lose a message ---------------------------------------------------------------
@pytest.mark.parametrize("service", [
    Service(status=500),
    Service(status=404),
    Service(raises=httpx.ConnectError("refused")),
    Service(raises=httpx.ReadTimeout("slow")),
    Service(answer={"nothing": "here"}),
    Service(answer={"summary": ""}),
    Service(answer={"summary": "   "}),
    Service(answer={"summary": "x" * 5000}),                   # not shorter than the original
])
def test_any_failure_sends_the_original_unchanged(service):
    ph, _ = make(service=service)
    out = condense(ph, event())
    assert out.text == LONG


def test_a_failure_is_remembered_and_shown_then_cleared_by_the_next_success():
    ph, _ = make(service=Service(status=500))
    condense(ph, event())
    assert ph.last_ok is False and "HTTPStatusError" in ph.status()
    ph2, _ = make()
    condense(ph2, event())
    assert ph2.last_ok is True and "failed" not in ph2.status()


def test_nothing_secret_or_private_reaches_the_log(caplog):
    ph, _ = make(service=Service(status=500),
                 env={"PHRASER_URL": "http://phraser:8080/summarize/path-key-123", "PHRASER_TOKEN": "tok-abc-999"})
    with caplog.at_level(logging.DEBUG):
        condense(ph, event(text="PRIVATE-TEXT " * 60))
    logged = caplog.text + ph.status()
    for secret in ("tok-abc-999", "path-key-123", "PRIVATE-TEXT"):
        assert secret not in logged, secret
    assert "phraser:8080" in ph.status()


# in the core -----------------------------------------------------------------------
class Sink:
    name, addr = "console", "console/default"

    def __init__(self):
        self.sent = []

    async def send(self, event):
        self.sent.append(event)
        return "ref"

    async def update(self, ref, event):
        self.sent.append(event)


def core_with(phraser_obj, cfg=None):
    cfg = cfg or cfg_of()
    sink = Sink()
    core = Core(cfg, State(":memory:"), {"console/default": sink})
    core.phraser = phraser_obj
    return core, sink


def test_the_core_condenses_a_listed_type_once_per_event():
    ph, service = make()
    core, sink = core_with(ph)
    asyncio.run(core.publish(event()))
    assert [e.text for e in sink.sent] == ["Done. Two things wait on you.\n(summary)"]
    assert len(service.calls) == 1


def test_the_core_leaves_an_unlisted_type_alone_and_never_calls_the_service():
    ph, service = make()
    core, sink = core_with(ph)
    asyncio.run(core.publish(event(type="approval_required")))
    assert sink.sent[0].text == LONG and service.calls == []


def test_the_core_sends_the_original_when_the_service_is_down():
    ph, service = make(service=Service(raises=httpx.ConnectError("refused")))
    core, sink = core_with(ph)
    asyncio.run(core.publish(event()))
    assert sink.sent[0].text == LONG                              # delivered, not lost


def test_the_core_without_a_phraser_behaves_exactly_as_before():
    core, sink = core_with(None)
    asyncio.run(core.publish(event()))
    assert sink.sent[0].text == LONG


def test_an_event_that_is_not_delivered_anywhere_costs_no_call():
    cfg = parse_config({"turnstone": {"url": "http://x"}, "channels": {"console": {"enabled": True}},
                        "notifications": {"job_finished": {"enabled": False}}})
    ph, service = make()
    ph.cfg = cfg
    core, sink = core_with(ph, cfg)
    assert asyncio.run(core.publish(event())) == {} and service.calls == []
