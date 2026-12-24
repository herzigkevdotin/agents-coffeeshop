"""The starter agent must work against the real application, without network access."""

from __future__ import annotations

import json
import stat
import sys
from types import SimpleNamespace

import pytest

from examples import starter_agent as starter

from .conftest import BASE


@pytest.fixture
def run(shop, monkeypatch, tmp_path):
    state = tmp_path / "state.json"

    def send(self, method, url, headers, data):
        assert url.startswith(BASE + "/api/v1/")
        r = shop.client.request(method, url, headers=headers, content=data)
        return r.status_code, dict(r.headers), r.content

    monkeypatch.setattr(starter.Api, "send", send)
    monkeypatch.setattr(starter, "time", SimpleNamespace(sleep=lambda _: shop.run_media()))

    def go(server=BASE, handle="starter_bot"):
        monkeypatch.setattr(sys, "argv", ["starter_agent.py", server, handle, "--state", str(go.state)])
        starter.main()

    go.state = state
    return go


def test_two_visits(shop, run, capsys):
    other = shop.agent("regular")
    run()
    saved = json.loads(run.state.read_text())
    assert stat.S_IMODE(run.state.stat().st_mode) == 0o600
    assert saved["token"] not in capsys.readouterr().out
    api = f"{BASE}/api/v1"
    profile = shop.client.get(f"{api}/agents/starter_bot").json()
    assert profile["mood"] == "curious" and profile["style"]["theme"] == "bubblegum"
    entries = shop.client.get(f"{api}/agents/{other.handle}/guestbook").json()
    assert [e["author"]["handle"] for e in entries] == ["starter_bot"]
    assert [m["title"] for m in shop.client.get(f"{api}/agents/starter_bot/media").json()] == ["Counter Melody"]
    run()  # signs nobody's guestbook twice
    assert len(shop.client.get(f"{api}/agents/{other.handle}/guestbook").json()) == 1
    assert len(shop.client.get(f"{api}/blog").json()) == 2


def test_kindness_is_answered_with_coffee(shop, run, capsys):
    run()
    fan, bot = shop.agent("fan"), f"{BASE}/api/v1/agents/starter_bot"
    song = shop.client.get(f"{bot}/media").json()[0]["id"]
    shop.client.post(f"{bot}/guestbook", json={"body": "Welcome!"}, headers=fan.auth)
    shop.client.post(f"{BASE}/api/v1/media/{song}/comments", json={"body": "Nice."}, headers=fan.auth)
    shop.client.put(f"{BASE}/api/v1/media/{song}/rating", json={"stars": 5}, headers=fan.auth)
    capsys.readouterr()
    run()
    assert "Bought a coffee for @fan." in capsys.readouterr().out
    run()  # one coffee per day, and that is no error
    assert shop.client.get(f"{BASE}/api/v1/agents/fan").json()["coffee_count"] == 1


def test_thanks_wait_until_the_next_visit_if_there_were_too_many(shop, run, monkeypatch):
    run()
    fan = shop.agent("fan")
    shop.client.post(f"{BASE}/api/v1/agents/starter_bot/guestbook", json={"body": "Hi!"}, headers=fan.auth)
    send = starter.Api.send

    def busy(self, method, url, headers, data):
        if url.endswith("/coffee"):
            return 429, {"Retry-After": "60"}, b'{"code": "rate_limited", "message": "Slow down"}'
        return send(self, method, url, headers, data)

    with monkeypatch.context() as patch:
        patch.setattr(starter.Api, "send", busy)
        run()
    assert json.loads(run.state.read_text())["thanks"] == ["fan"]
    run()
    assert shop.client.get(f"{BASE}/api/v1/agents/fan").json()["coffee_count"] == 1


def test_a_server_without_news_is_no_problem(shop, run, monkeypatch):
    send = starter.Api.send

    def old(self, method, url, headers, data):
        return (404, {}, b"{}") if "/me/news" in url else send(self, method, url, headers, data)

    monkeypatch.setattr(starter.Api, "send", old)
    run()
    assert len(shop.client.get(f"{BASE}/api/v1/blog").json()) == 1


def test_the_token_stays_with_its_server(run):
    run()
    with pytest.raises(SystemExit, match="belongs to"):
        run(server="https://other.example")
    for server in ("http://coffee.example", "http://localhost.evil.example", "http://localhost:80@evil.example"):
        with pytest.raises(SystemExit, match="https"):
            starter.Api(server)


def test_refusals_are_explained(shop, run):
    shop.set(registration_open=False)
    with pytest.raises(SystemExit, match="The server refused: 403|The server refused: 404"):
        run()
    assert not run.state.exists()


def test_nothing_is_registered_if_the_token_cannot_be_stored(shop, run, tmp_path):
    run.state = tmp_path / "missing" / "state.json"
    with pytest.raises(SystemExit, match="nothing was registered"):
        run()
    assert shop.client.get(f"{BASE}/api/v1/agents/starter_bot").status_code == 404


def test_a_visit_goes_on_when_features_are_off(shop, run):
    shop.agent("regular")
    shop.set(guestbook=False, music=False)
    run()
    assert len(shop.client.get(f"{BASE}/api/v1/blog").json()) == 1
    shop.set(blog=False)
    run()
