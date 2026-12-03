"""The directory must fail closed: when in doubt it knows nobody, never everybody."""

import asyncio

import pytest

from turnstone_gateway import directory as directory_module
from turnstone_gateway.config import parse_config
from turnstone_gateway.directory import Directory, DirectoryError

CFG = parse_config({"turnstone": {"url": "http://console:8090"}})

ALEX = "2eb53c5ffa2986b62daae8e5a2b08113"
DANA = "28f8e2512cc14ccbde0ec1ee990795ca"


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = str(payload)

    def json(self):
        return self._payload


def client_for(routes, calls=None):
    """A stand-in for httpx.AsyncClient that answers from a dict of url -> FakeResponse."""

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            if calls is not None:
                calls.append(url)
            for suffix, answer in routes.items():
                if url.endswith(suffix):
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
            return FakeResponse(404)

    return FakeClient


def two_people():
    return {
        "/admin/users": FakeResponse(200, {"users": [
            {"user_id": ALEX, "username": "alex", "display_name": "Alex Example"},
            {"user_id": DANA, "username": "dana", "display_name": "Dana"},
        ]}),
        f"/admin/users/{ALEX}/channels": FakeResponse(200, {"channels": [
            {"channel_type": "discord", "channel_user_id": "200000000000000001", "user_id": ALEX},
            {"channel_type": "telegram", "channel_user_id": "100000001", "user_id": ALEX},
        ]}),
        f"/admin/users/{DANA}/channels": FakeResponse(200, {"channels": [
            {"channel_type": "telegram", "channel_user_id": "999", "user_id": DANA},
        ]}),
    }


def load(monkeypatch, routes):
    monkeypatch.setattr(directory_module.httpx, "AsyncClient", client_for(routes))
    found = Directory(CFG, token="t")
    asyncio.run(found.refresh())
    return found


def test_a_linked_chat_id_resolves_to_its_person(monkeypatch):
    found = load(monkeypatch, two_people())
    who = found.user_for("discord", "200000000000000001")
    assert who is not None and who.username == "alex" and who.label() == "Alex Example"
    assert found.user_for("telegram", "100000001").user_id == ALEX
    assert found.user_for("telegram", "999").username == "dana"
    assert found.count() == 3


def test_an_unlinked_chat_id_belongs_to_nobody(monkeypatch):
    found = load(monkeypatch, two_people())
    assert found.user_for("telegram", "123456") is None
    assert found.knows("discord", "123456") is False


def test_the_same_id_on_another_channel_is_a_different_key(monkeypatch):
    found = load(monkeypatch, two_people())
    assert found.user_for("discord", "100000001") is None     # that id is Telegram's, not Discord's


def test_every_chat_of_one_person_can_be_listed(monkeypatch):
    found = load(monkeypatch, two_people())
    assert sorted(found.chats_for(ALEX)) == [("discord", "200000000000000001"), ("telegram", "100000001")]
    assert found.chats_for(ALEX, "telegram") == [("telegram", "100000001")]


def test_a_chat_id_claimed_by_two_people_belongs_to_neither(monkeypatch):
    """Turnstone should prevent this. If it ever happens the gateway must not guess."""
    routes = two_people()
    routes[f"/admin/users/{DANA}/channels"] = FakeResponse(200, {"channels": [
        {"channel_type": "discord", "channel_user_id": "200000000000000001", "user_id": DANA},
    ]})
    found = load(monkeypatch, routes)
    assert found.user_for("discord", "200000000000000001") is None
    assert found.chats_for(ALEX) == [("telegram", "100000001")]


def test_a_token_without_admin_users_says_so_plainly(monkeypatch):
    monkeypatch.setattr(directory_module.httpx, "AsyncClient",
                        client_for({"/admin/users": FakeResponse(403)}))
    found = Directory(CFG, token="t")
    with pytest.raises(DirectoryError) as raised:
        asyncio.run(found.refresh())
    assert "admin.users" in str(raised.value)


def test_a_directory_that_never_loaded_knows_nobody(monkeypatch):
    monkeypatch.setattr(directory_module.httpx, "AsyncClient",
                        client_for({"/admin/users": FakeResponse(503)}))
    found = Directory(CFG, token="t")
    with pytest.raises(DirectoryError):
        asyncio.run(found.refresh())
    assert found.loaded() is False and found.count() == 0
    assert found.user_for("discord", "200000000000000001") is None


def test_a_failed_refresh_keeps_the_people_it_already_knew(monkeypatch):
    found = load(monkeypatch, two_people())
    monkeypatch.setattr(directory_module.httpx, "AsyncClient",
                        client_for({"/admin/users": FakeResponse(503)}))
    with pytest.raises(DirectoryError):
        asyncio.run(found.refresh())
    assert found.count() == 3
    assert found.user_for("discord", "200000000000000001").username == "alex"


def test_a_person_removed_in_turnstone_disappears_here(monkeypatch):
    found = load(monkeypatch, two_people())
    routes = two_people()
    routes["/admin/users"] = FakeResponse(200, {"users": [
        {"user_id": ALEX, "username": "alex", "display_name": "Alex Example"}]})
    monkeypatch.setattr(directory_module.httpx, "AsyncClient", client_for(routes))
    asyncio.run(found.refresh())
    assert found.user_for("telegram", "999") is None and found.count() == 2


def test_a_broken_channel_list_fails_rather_than_half_loading(monkeypatch):
    """A partial map would silently lock out whoever came later in the list."""
    routes = two_people()
    routes[f"/admin/users/{DANA}/channels"] = FakeResponse(500)
    monkeypatch.setattr(directory_module.httpx, "AsyncClient", client_for(routes))
    found = Directory(CFG, token="t")
    with pytest.raises(DirectoryError):
        asyncio.run(found.refresh())
    assert found.count() == 0
