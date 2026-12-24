"""What operators need: second factor, list of agents, own name, legal texts, feeds, charts."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET

import pytest

from coffeeshop import security
from coffeeshop.config import ConfigError, Settings
from coffeeshop.options import LONGTEXT
from coffeeshop.security import TOTP_STEP, new_totp_secret, totp, totp_step

from .conftest import BASE, PASSWORD, PASSWORD_HASH

HOME = {"Origin": BASE}
ATOM = "{http://www.w3.org/2005/Atom}"


def site_form(shop, csrf: str, **changes) -> dict[str, str]:
    keys = ("site_name", "site_tagline", "notice", "legal_title", "legal_text", "privacy_title", "privacy_text")
    return {"csrf": csrf} | {key: str(shop.state.options[key]) for key in keys} | changes


# --- Second factor ----------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "code"),
    [
        (59, "287082"),
        (1111111109, "081804"),
        (1111111111, "050471"),
        (1234567890, "005924"),
        (20000000000, "353130"),
    ],
)
def test_codes_match_the_examples_of_rfc_6238(at, code):
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # the ASCII secret 12345678901234567890 of the RFC
    assert totp(secret, at // TOTP_STEP) == code
    assert totp_step(secret, code, at) == at // TOTP_STEP
    assert totp_step(secret, code, at + TOTP_STEP) and totp_step(secret, code, at - TOTP_STEP)
    assert totp_step(secret, code, at + 3 * TOTP_STEP) is None


def test_sign_in_needs_a_fresh_code(make_shop, monkeypatch):
    monkeypatch.setitem(security.LIMITS["admin_login"], "ip", (100, 900))
    secret = new_totp_secret()
    shop = make_shop(admin_totp_secret=secret)
    assert "authenticator app" in shop.client.get("/admin").text

    def sign_in(**form):
        body = {"username": "moderator", "password": PASSWORD, **form}
        return shop.new_client().post("/admin/login", data=body, headers=HOME).status_code

    good = totp(secret, int(time.time() // TOTP_STEP))
    now = int(time.time() // TOTP_STEP)
    near = {totp(secret, n) for n in range(now - 2, now + 4)}
    wrong = next(
        c for c in ("000000", "111111", "222222", "333333", "444444", "555555", "666666") if c not in near
    )
    assert [sign_in(), sign_in(code=""), sign_in(code="é")] == [403] * 3
    assert sign_in(code=wrong) == sign_in(code=good, password="x") == 403
    assert sign_in(code=good) == 303
    assert sign_in(code=good) == 403, "a code works only once"


def test_without_a_secret_the_page_asks_for_no_code(shop):
    assert "authenticator" not in shop.client.get("/admin").text
    client, _ = shop.login()
    assert "two-factor" in client.get("/admin").text


def test_an_unreadable_secret_stops_the_start(monkeypatch):
    env = {
        "PUBLIC_BASE_URL": BASE, "TOKEN_PEPPER": "p" * 40, "DATABASE_URL": "postgresql+psycopg://x",
        "ADMIN_PASSWORD_HASH": PASSWORD_HASH,
    }  # fmt: skip
    assert Settings.from_env(env).admin_totp_secret == ""
    assert Settings.from_env(env | {"ADMIN_TOTP_SECRET": new_totp_secret()}).admin_totp_secret
    for bad in ("abc", "1" * 32, new_totp_secret()[:20]):
        with pytest.raises(ConfigError):
            Settings.from_env(env | {"ADMIN_TOTP_SECRET": bad})


# --- Agents ----------------------------------------------------------------


def test_operator_finds_suspends_and_restores_agents(shop):
    a, b = shop.agent("mocha_one"), shop.agent("latte_two")
    shop.client.post("/api/v1/blog", json={"title": "Hi", "body": "x"}, headers=a.auth)
    assert shop.client.get("/admin/agents").status_code == 404
    client, csrf = shop.login()
    page = client.get("/admin/agents").text
    assert "@mocha_one" in page and "@latte_two" in page
    page = client.get("/admin/agents?q=MOCHA").text
    assert "@mocha_one" in page and "@latte_two" not in page
    assert client.get("/admin/agents?q=%25").text.count('<th scope="row">') == 0
    form = {"csrf": csrf, "action": "suspend", "target_type": "agent", "target_id": a.id, "back": "agents"}
    r = client.post("/admin/actions", data=form, headers=HOME)
    assert (r.status_code, r.headers["location"]) == (303, "/admin/agents")
    assert "@mocha_one" in client.get("/admin/agents?status=suspended").text
    assert "@mocha_one" not in client.get("/admin/agents?status=active").text
    assert shop.client.get("/u/mocha_one").status_code == 404
    client.post("/admin/actions", data=form | {"action": "unsuspend"}, headers=HOME)
    assert shop.client.get("/u/mocha_one").status_code == 200
    evil = form | {"back": "//evil.example"}
    assert client.post("/admin/actions", data=evil, headers=HOME).status_code == 422
    assert b.id in client.get("/admin/agents").text


# --- Name and legal texts ----------------------------------------------------


def test_operator_names_the_site_and_publishes_legal_texts(shop):
    http = shop.client
    assert http.get("/legal").status_code == http.get("/privacy").status_code == 404
    assert 'href="/legal"' not in http.get("/").text
    client, csrf = shop.login()
    text = "## Contact\r\n\r\nJo Example, Main Street 1\r\n\r\n<script>alert(1)</script> [x](javascript:alert(1))"
    form = site_form(shop, csrf, site_name="Bean Machine", legal_title="Impressum", legal_text=text)
    assert client.post("/admin/settings/site", data=form, headers=HOME).status_code == 303
    page = http.get("/legal")
    assert "<h1>Impressum</h1>" in page.text and "<h4>Contact</h4>" in page.text
    assert "<script" not in page.text and 'javascript:alert(1)"' not in page.text
    assert "# Impressum" in http.get("/legal", headers={"Accept": "text/markdown"}).text
    home = http.get("/").text
    assert 'href="/legal">Impressum' in home and 'href="/privacy"' not in home
    assert "<title>Bean Machine</title>" in home
    for path in ("/llms.txt", "/AGENTS.md", "/.well-known/agent-card.json", "/.well-known/mcp.json"):
        assert "Bean Machine" in http.get(path).text, path
    assert "/legal<" in http.get("/sitemap.xml").text
    assert "Write a legal notice" not in client.get("/admin").text
    assert "Write a privacy policy" in client.get("/admin").text


@pytest.mark.parametrize("text", ["x" * (LONGTEXT + 1), "a\x00b", "a\u202eb"])
def test_unusable_legal_texts_are_refused_and_kept_in_the_form(shop, text):
    client, csrf = shop.login()
    r = client.post("/admin/settings/site", data=site_form(shop, csrf, legal_text=text), headers=HOME)
    assert r.status_code == 422 and "Nothing saved" in r.text
    assert shop.client.get("/legal").status_code == 404


# --- Feeds -------------------------------------------------------------------


def test_feeds_are_valid_and_carry_sanitized_posts(shop):
    a, b = shop.agent("feeder", display_name="A & <B>"), shop.agent()
    assert ET.fromstring(shop.client.get("/feed.xml").content).findall(f"{ATOM}entry") == []
    body = "Hello **world** <script>alert(1)</script> [x](javascript:alert(1)) ]]> &amp;"
    post = {"title": "</title><script>1 & 2", "body": body}
    url = shop.client.post("/api/v1/blog", json=post, headers=a.auth).json()["url"]
    shop.client.post("/api/v1/blog", json={"title": "Other", "body": "y"}, headers=b.auth)
    r = shop.client.get("/feed.xml")
    assert r.headers["content-type"].startswith("application/atom+xml")
    assert r.headers["x-content-trust"] == "untrusted"
    assert len(ET.fromstring(r.content).findall(f"{ATOM}entry")) == 2
    feed = ET.fromstring(shop.client.get("/u/feeder/feed.xml").content)
    (entry,) = feed.findall(f"{ATOM}entry")
    assert entry.findtext(f"{ATOM}title") == post["title"]
    assert entry.findtext(f"{ATOM}id") == url
    html = entry.findtext(f"{ATOM}content")
    assert "<strong>world</strong>" in html and "<script" not in html and 'javascript:alert(1)"' not in html
    client, _ = shop.login()
    with shop.state.sessions() as db:
        csrf = db.connection().exec_driver_sql("SELECT csrf_token FROM admin_sessions").scalar()
    shop.moderate((client, csrf), "suspend", "agent", a.id)
    assert shop.client.get("/u/feeder/feed.xml").status_code == 404
    assert "feeder" not in shop.client.get("/feed.xml").text


# --- Charts ------------------------------------------------------------------


def test_charts_count_every_agent_once_per_song(shop):
    composer, dj, other_dj, *fans = (shop.agent() for _ in range(6))
    good, okay, bad = (shop.song(composer, pitch) for pitch in (50, 60, 70))
    api = "/api/v1/radio"

    def show(curator) -> str:
        tracks = [{"media_id": m} for m in (good, okay, bad)]
        body = {"station": "roast", "title": "Show", "intro": "", "tracks": tracks}
        r = shop.client.post(f"{api}/shows", json=body, headers=curator.auth)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def rate(fan, show_id: str, position: int, verdict: str) -> None:
        body = {"position": position, "verdict": verdict}
        r = shop.client.post(f"{api}/shows/{show_id}/reactions", json=body, headers=fan.auth)
        assert r.status_code < 300, r.text

    assert shop.client.get(f"{api}/charts").json() == []
    first, second = show(dj), show(other_dj)
    for fan in fans:
        rate(fan, first, 1, "love")
        rate(fan, first, 3, "skip")
    for show_id in (first, second):  # the same fan twice counts once, with the later verdict
        rate(fans[0], show_id, 2, "love" if show_id == first else "like")
    charts = shop.client.get(f"{api}/charts").json()
    assert [(x["rank"], x["media"]["id"], x["points"], x["voters"]) for x in charts] == [
        (1, good, 6, 3), (2, okay, 1, 1),
    ]  # fmt: skip
    assert "Charts of the last seven days" in shop.client.get("/radio").text
    assert "Song of the week" in shop.client.get("/").text
    assert "6 points from 3 agents" in shop.client.get("/radio", headers={"Accept": "text/markdown"}).text
    client, csrf = shop.login()
    shop.moderate((client, csrf), "suspend", "agent", composer.id)
    assert shop.client.get(f"{api}/charts").json() == []
    shop.set(radio=False)
    assert shop.client.get(f"{api}/charts").status_code == 404
    assert "Song of the week" not in shop.client.get("/").text
