"""Telegram channel against a fake Bot API. No network."""
import asyncio
import json

import pytest

from turnstone_gateway import channels
from turnstone_gateway.channels.telegram import TelegramError, parse_ids, render_text
from turnstone_gateway.config import ConfigError, parse_config
from turnstone_gateway.core import Core
from turnstone_gateway.events import Action, Event
from turnstone_gateway.state import State

ME, OTHER, STRANGER = "100000001", "100000002", "999"
KEY = "a" * 32 + ":" + "b" * 32


class FakeApi:
    def __init__(self):
        self.calls, self.blocked, self.updates, self.next_id = [], set(), [], 100

    async def __call__(self, method, params=None, http_timeout=20.0):
        params = params or {}
        self.calls.append((method, params))
        if method == "getMe":
            return {"username": "AlexTurnstoeBot"}
        if method == "getUpdates":
            await asyncio.sleep(0.01)
            batch, self.updates = self.updates, []
            return batch
        if method == "sendMessage":
            if str(params["chat_id"]) in self.blocked:
                raise TelegramError("Forbidden: bot can't initiate conversation with a user", 403)
            self.next_id += 1
            return {"message_id": self.next_id}
        return True

    def of(self, method):
        return [p for m, p in self.calls if m == method]


def make(monkeypatch, ids=ME, token="123:abc", extra=None):
    monkeypatch.setenv("TELEGRAM_TOKEN", token) if token else monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_AUTH_USER_ID", ids)
    cfg = parse_config({"turnstone": {"url": "http://x"},
                        "channels": {"telegram": {"enabled": True, **(extra or {})}},
                        "notifications": {n: {"enabled": True} for n in
                                          ("approval_required", "approval_handled", "job_finished", "unauthorized_user")}})
    built = channels.build(cfg.channels)
    core = Core(cfg, State(":memory:"), built)
    api = FakeApi()
    built["telegram/default"]._transport = api
    return core, built["telegram/default"], api


def run(core, body):
    async def go():
        await core.start()
        try:
            await body()
            await core.drain()
        finally:
            await core.stop()
    asyncio.run(go())


def test_parse_ids_accepts_comma_separated_lists_and_drops_junk():
    assert parse_ids("100000001") == {"100000001"}
    assert parse_ids("100000001,100000002") == {"100000001", "100000002"}
    assert parse_ids(" 100000001, 100000002 ; 81234 ") == {"100000001", "100000002", "81234"}
    assert parse_ids("", None, []) == set() and parse_ids("abc, -5, 1.5, @alex") == set()
    assert parse_ids("1", [2, "3", "x"]) == {"1", "2", "3"}


def test_refuses_to_start_without_allowlist_or_token(monkeypatch):
    core, tg, api = make(monkeypatch, ids="")
    run(core, lambda: asyncio.sleep(0))
    assert "telegram" not in core.channels and api.calls == []          # switched off before any API call
    core, tg, api = make(monkeypatch, token="")
    run(core, lambda: asyncio.sleep(0))
    assert "telegram" not in core.channels
    with pytest.raises(ConfigError, match="TELEGRAM_AUTH_USER_ID"):
        asyncio.run(make(monkeypatch, ids="not-a-number")[1].start(None))


def test_messages_go_to_every_allowed_user_and_only_to_them(monkeypatch):
    core, tg, api = make(monkeypatch, ids=f"{ME}, {OTHER}")

    async def body():
        await core.publish(Event(type="job_finished", title="Finished: X", text="All done."))

    run(core, body)
    sent = api.of("sendMessage")
    assert sorted(p["chat_id"] for p in sent) == [int(ME), int(OTHER)]
    assert sent[0]["text"].endswith("Finished: X\n\nAll done.") and "reply_markup" not in sent[0]


def test_user_who_never_pressed_start_does_not_block_the_others(monkeypatch):
    core, tg, api = make(monkeypatch, ids=f"{ME},{OTHER}")
    api.blocked.add(OTHER)
    refs = {}

    async def body():
        refs.update(await core.publish(Event(type="job_finished", text="x", key="k")))

    run(core, body)
    assert refs["telegram/default"].startswith(ME + ":") and "," not in refs["telegram/default"]


def test_stranger_gets_no_reply_and_is_reported_once(monkeypatch):
    core, tg, api = make(monkeypatch)

    async def body():
        for _ in range(3):
            await tg.handle_update({"update_id": 1, "message": {"from": {"id": int(STRANGER), "username": "eve"},
                                                                "chat": {"id": int(STRANGER), "type": "private"}, "text": "/start"}})
        await tg.handle_update({"update_id": 2, "callback_query": {"id": "cb", "from": {"id": int(STRANGER)}, "data": "whatever"}})
        await core.drain()

    run(core, body)
    to_stranger = [p for m, p in api.calls if str(p.get("chat_id")) == STRANGER or m == "answerCallbackQuery"]
    assert to_stranger == []                                                  # nothing at all goes back to them
    reports = [p for p in api.of("sendMessage") if "Unauthorized Telegram user" in p["text"]]
    assert len(reports) == 1 and reports[0]["chat_id"] == int(ME) and "eve" in reports[0]["text"]


def test_allowed_user_gets_a_reply_in_private_chat_but_groups_are_ignored(monkeypatch):
    core, tg, api = make(monkeypatch)

    async def body():
        await tg.handle_update({"update_id": 1, "message": {"from": {"id": int(ME)}, "chat": {"id": -100, "type": "group"}, "text": "hi"}})
        assert api.of("sendMessage") == []
        await tg.handle_update({"update_id": 2, "message": {"from": {"id": int(ME)}, "chat": {"id": int(ME), "type": "private"}, "text": "/start"}})

    run(core, body)
    assert len(api.of("sendMessage")) == 1 and "Commands are not available" in api.of("sendMessage")[0]["text"]


def test_buttons_use_short_tokens_and_are_cleaned_up_when_handled(monkeypatch):
    core, tg, api = make(monkeypatch)
    actions = (Action("approve", "Approve", "positive"), Action("deny", "Deny", "danger"), Action("always", "Always approve"))

    async def body():
        await core.publish(Event(type="approval_required", title="Approval needed: X", text="bash: ls", key=KEY, actions=actions))
        row = api.of("sendMessage")[0]["reply_markup"]["inline_keyboard"][0]
        assert [b["text"] for b in row] == ["Approve", "Deny", "Always approve"]
        assert all(len(b["callback_data"].encode()) <= 64 for b in row)
        token = row[1]["callback_data"]
        assert json.loads(core.state.kv_get("tgcb:" + token)) == ["deny", KEY]
        await tg.handle_update({"update_id": 5, "callback_query": {"id": "cb1", "from": {"id": int(ME)}, "data": token}})
        answer = api.of("answerCallbackQuery")[-1]
        assert answer["callback_query_id"] == "cb1" and "Nothing was changed" in answer["text"]   # core has no approvals handler here
        await core.update("approval_required", KEY, Event(type="approval_handled", text="Handled elsewhere.", key=KEY))
        edit = api.of("editMessageText")[0]
        assert edit["chat_id"] == int(ME) and "Handled elsewhere." in edit["text"] and "reply_markup" not in edit
        assert core.state.kv_get("tgcb:" + token) is None
        await tg.handle_update({"update_id": 6, "callback_query": {"id": "cb2", "from": {"id": int(ME)}, "data": token}})
        assert "no longer valid" in api.of("answerCallbackQuery")[-1]["text"]

    run(core, body)


def test_render_text_and_limit():
    assert render_text(Event(type="job_finished", title="Finished: X", text="ok")).endswith("Finished: X\n\nok")
    assert len(render_text(Event(type="job_finished", text="x" * 9000))) == 4096


def test_nothing_can_be_sent_to_a_chat_that_is_not_on_the_list(monkeypatch):
    core, tg, api = make(monkeypatch)

    async def body():
        for method, params in (("sendMessage", {"chat_id": int(STRANGER), "text": "hi"}),
                               ("sendMessage", {"chat_id": -1001234, "text": "to a group"}),
                               ("editMessageText", {"chat_id": STRANGER, "message_id": 1, "text": "x"}),
                               ("sendPhoto", {"chat_id": "@somechannel"})):
            with pytest.raises(TelegramError, match="allowlist"):
                await tg._api(method, params)
        assert await tg._api("sendMessage", {"chat_id": int(ME), "text": "ok"}) == {"message_id": 101}

    run(core, body)
    assert [(m, p["chat_id"]) for m, p in api.calls if "chat_id" in p] == [("sendMessage", int(ME))]


def test_user_removed_from_the_list_is_no_longer_written_to(monkeypatch):
    core, tg, api = make(monkeypatch, ids=f"{ME},{OTHER}")
    mark = []

    async def body():
        await core.publish(Event(type="approval_required", text="bash: ls", key=KEY))
        tg.allowed.discard(OTHER)                              # as if the variable was changed and the gateway restarted
        mark.append(len(api.calls))
        await core.update("approval_required", KEY, Event(type="approval_handled", text="Handled.", key=KEY))
        await core.publish(Event(type="job_finished", text="done"))
        await tg.handle_update({"update_id": 9, "message": {"from": {"id": int(OTHER)}, "chat": {"id": int(OTHER), "type": "private"}, "text": "hi"}})

    run(core, body)
    after = api.calls[mark[0]:]                                # everything after the user was removed
    assert OTHER not in {str(p.get("chat_id")) for m, p in after if m in ("editMessageText", "sendMessage") and "Unauthorized" not in p.get("text", "")}
    assert [p["chat_id"] for p in api.of("editMessageText")] == [int(ME)]


def test_button_press_from_a_group_or_foreign_chat_is_ignored(monkeypatch):
    core, tg, api = make(monkeypatch)

    async def body():
        await core.publish(Event(type="approval_required", text="x", key=KEY, actions=(Action("approve", "Approve"),)))
        token = api.of("sendMessage")[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        await tg.handle_update({"update_id": 7, "callback_query": {"id": "cb", "from": {"id": int(ME)}, "data": token,
                                                                    "message": {"chat": {"id": -100, "type": "group"}}}})
        assert api.of("answerCallbackQuery") == []
        await tg.handle_update({"update_id": 8, "callback_query": {"id": "cb", "from": {"id": int(ME)}, "data": token,
                                                                    "message": {"chat": {"id": int(ME), "type": "private"}}}})
        assert len(api.of("answerCallbackQuery")) == 1

    run(core, body)


def test_commands_from_an_allowed_user_reach_the_core_and_strangers_do_not(monkeypatch):
    core, tg, api = make(monkeypatch)
    seen = []

    class Cmds:
        def cached_catalog(self): return {"personas": [{"name": "engineer"}], "models": ["Qwen3.8Local"]}
        async def catalog(self): return self.cached_catalog()
        async def run(self, channel, user_id, name, args):
            seen.append((channel, user_id, name, dict(args)))
            return "Started."

    core.commands = Cmds()

    def msg(uid, text):
        return {"update_id": 1, "message": {"from": {"id": int(uid)}, "chat": {"id": int(uid), "type": "private"}, "text": text}}

    async def body():
        await tg.handle_update(msg(ME, "/new engineer Fix the build"))
        await tg.handle_update(msg(STRANGER, "/new engineer rm -rf everything"))
        await tg.handle_update(msg(ME, "hello"))
        await core.drain()

    run(core, body)
    assert seen == [("telegram/default", ME, "new", {"persona": "engineer", "text": "Fix the build"})]
    texts = [p["text"] for p in api.of("sendMessage") if p["chat_id"] == int(ME)]
    assert texts[0] == "Started." and "Send /help" in texts[1]
    assert [m for m, p in api.calls if m == "setMyCommands"] == ["setMyCommands"]


def test_the_token_and_the_allowlist_can_come_from_files(monkeypatch, tmp_path):
    token_file = tmp_path / "telegram_token"
    token_file.write_text("123:from-a-file\n", encoding="utf-8")
    ids_file = tmp_path / "telegram_auth_user_id"
    ids_file.write_text(f"{ME}, {OTHER}\n", encoding="utf-8")
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_AUTH_USER_ID", raising=False)
    cfg = parse_config({"turnstone": {"url": "http://x"},
                        "channels": {"telegram": {"enabled": True, "token_file": str(token_file),
                                                  "allowed_user_ids_file": str(ids_file)}},
                        "notifications": {"job_finished": {"enabled": True}}})
    built = channels.build(cfg.channels)
    core = Core(cfg, State(":memory:"), built)
    tg, api = built["telegram/default"], FakeApi()
    tg._transport = api

    async def body():
        assert tg.allowed == {ME, OTHER}
        await core.publish(Event(type="job_finished", text="done"))

    run(core, body)
    assert sorted(p["chat_id"] for p in api.of("sendMessage")) == sorted([int(ME), int(OTHER)])
