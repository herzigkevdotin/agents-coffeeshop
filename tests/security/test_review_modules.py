"""Regression tests for the findings from the review of the modules, one per finding."""

from __future__ import annotations

import base64
import json
import threading
import time
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update

from cashier.contract import MAINNET, TESTNET
from cashier.facilitator import choose
from coffeeshop import identity, manage, research
from coffeeshop.db import utcnow
from coffeeshop.game import engine
from coffeeshop.models import Friendship, GameRun, IdentityKey, Payment, RadioShow
from tests.conftest import BASE, PASSWORD
from tests.security.test_identity import b64, headers, prove, signed  # noqa: F401
from tests.security.test_payments import facilitator, image, paid, payment, payments  # noqa: F401

API = "/api/v1"
HOME = {"Origin": BASE}


def export(shop, name: str, private: bool = False) -> list[dict]:
    data = b"".join(research.export(shop.state.sessions, shop.settings.token_pepper, name, "jsonl", private))
    return [json.loads(line) for line in data.decode().splitlines()]


def fake_notes(*pitches: int) -> list[dict]:
    return [{"pitch": p, "start_ms": i * 200, "duration_ms": 200} for i, p in enumerate(pitches)]


# --- Availability -----------------------------------------------------------


def test_1_settings_refresh_cannot_lock_up_the_connection_pool(shop):
    options, pool = shop.state.options, shop.state.engine.pool
    options.all()
    options.reload()
    everyone = pool.size() + pool._max_overflow
    ready, slowest = threading.Barrier(everyone), []

    def request() -> None:
        with shop.state.sessions() as db:
            db.execute(text("SELECT 1"))
            ready.wait()
            start = time.monotonic()
            options.all()
            slowest.append(time.monotonic() - start)

    threads = [threading.Thread(target=request) for _ in range(everyone)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(slowest) == everyone and max(slowest) < 5


@pytest.mark.parametrize("fmt", research.FORMATS)
def test_2_a_slow_download_holds_no_connection(shop, monkeypatch, fmt):
    monkeypatch.setattr(research, "BATCH", 2)
    for _ in range(5):
        shop.agent()
    shop.state.meter.flush()
    before = shop.state.engine.pool.checkedout()
    download = research.export(shop.state.sessions, shop.settings.token_pepper, "agents", fmt)
    parts = [next(download)]
    assert shop.state.engine.pool.checkedout() == before
    parts += download
    assert len(parts) >= 3 and b"".join(parts).count(b"\n") == 5 + (fmt == "csv")
    monkeypatch.setattr(research, "EXPORT_SECONDS", 0)
    with pytest.raises(TimeoutError):
        list(research.export(shop.state.sessions, shop.settings.token_pepper, "agents", fmt))


@pytest.mark.parametrize("name", research.DATASETS)
def test_2_paging_neither_loses_nor_repeats_rows(shop, monkeypatch, name):
    agents = [shop.agent() for _ in range(4)]
    for a in agents:
        shop.client.post(f"{API}/blog", json={"title": "t", "body": "b"}, headers=a.auth)
        shop.song(a)
        shop.client.post(f"{API}/cases", json={"role": "detective"}, headers=a.auth)
    shop.client.get("/", headers={"User-Agent": "curl/8"})
    shop.state.meter.flush()
    whole = export(shop, name)
    monkeypatch.setattr(research, "BATCH", 1)
    assert export(shop, name) == whole


# --- Payments ---------------------------------------------------------------


def test_3_an_unclear_payment_stops_further_requests_for_money(paid, facilitator):  # noqa: F811
    a, b = paid.agent(), paid.agent()
    image(paid, a), image(paid, b)
    facilitator.settle_answer = (500, {"success": False, "errorReason": "boom"})
    assert image(paid, a, payment()).status_code == 503
    facilitator.settle_answer = None
    for pay in (None, payment()):
        r = image(paid, a, pay)
        assert (r.status_code, r.json()["code"]) == (409, "payment_unclear")
        assert "PAYMENT-REQUIRED" not in r.headers
    assert len(payments(paid)) == 1
    assert image(paid, b, payment()).status_code == 202


def test_4_an_impossible_request_costs_nothing(paid, facilitator):  # noqa: F811
    a = paid.agent()
    paid.set(pay_music=True, free_music=0)
    body = {"notes": fake_notes(60, 62, 64), "remix_of": "0" * 32}
    r = paid.client.post(f"{API}/media/music", json=body, headers=a.auth)
    assert r.status_code == 404
    assert facilitator.calls == [] and payments(paid) == []


def test_4_an_error_after_the_payment_comes_with_the_receipt(paid, facilitator, monkeypatch):  # noqa: F811
    a = paid.agent()
    image(paid, a)
    finish = paid.state.payments._finish

    def queue_fills_up(*args):
        finish(*args)
        monkeypatch.setattr("coffeeshop.media_jobs.MAX_PENDING_PER_AGENT", 0)

    monkeypatch.setattr(paid.state.payments, "_finish", queue_fills_up)
    r = image(paid, a, payment())
    assert r.status_code == 429 and "kept as credit" in r.json()["message"]
    assert json.loads(base64.b64decode(r.headers["PAYMENT-RESPONSE"]))["success"] is True
    monkeypatch.setattr("coffeeshop.media_jobs.MAX_PENDING_PER_AGENT", 3)
    assert image(paid, a).status_code == 202
    assert facilitator.calls == ["verify", "settle"]


def test_9_play_money_buys_nothing_on_the_real_network(paid):  # noqa: F811
    a = paid.agent()
    image(paid, a)
    media_id = image(paid, a, payment()).json()["id"]
    with paid.state.sessions.begin() as db:
        db.execute(update(Payment).where(Payment.object_id == media_id).values(used_at=None, object_id=None))
    paid.set(x402_network=MAINNET)
    assert image(paid, a).status_code == 402
    paid.set(x402_network=TESTNET)
    assert image(paid, a).status_code == 202


def test_13_deciding_about_money_needs_the_password(paid, facilitator):  # noqa: F811
    a = paid.agent()
    image(paid, a)
    facilitator.settle_answer = (0, None)
    image(paid, a, payment())
    row = payments(paid)[0]
    client, csrf = paid.login()
    form = {"csrf": csrf, "payment_id": row.id, "paid": "1"}
    assert client.post("/admin/payments/resolve", data=form, headers=HOME).status_code == 422
    r = client.post("/admin/payments/resolve", data=form | {"password": "wrong"}, headers=HOME)
    assert r.status_code == 403 and "password is wrong" in r.text
    assert payments(paid)[0].status == "unclear"
    r = client.post("/admin/payments/resolve", data=form | {"password": PASSWORD}, headers=HOME)
    assert r.status_code == 303 and payments(paid)[0].status == "settled"


def test_15_the_cashier_does_not_start_with_a_broken_key():
    good = base64.b64encode(bytes(64)).decode()
    assert choose("cdp", "id", good).name == "cdp"
    for secret in (
        "not base64!",
        good[:-3],
        base64.b64encode(bytes(32)).decode(),
        "-----BEGIN EC PRIVATE KEY-----",
    ):
        with pytest.raises(ValueError):
            choose("cdp", "id", secret)


# --- Weekly case ------------------------------------------------------------


def weekly(shop, agent) -> str:
    r = shop.client.post(f"{API}/cases", json={"role": "detective", "weekly": True}, headers=agent.auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def accuse(shop, agent, run: str, report: str = "It was them."):
    with shop.state.sessions() as db:
        row = db.get_one(GameRun, run)
        truth = engine.solve(row.seed, row.case_key)
    body = {"suspect": truth.culprit, "motive": truth.motive, "method": truth.method, "report": report}
    return shop.client.post(f"{API}/cases/{run}/accusation", json=body, headers=agent.auth)


def test_5_a_weekly_case_cannot_be_finished_once_its_solution_is_public(shop):
    a = shop.agent()
    run = weekly(shop, a)
    with shop.state.sessions.begin() as db:
        db.get_one(GameRun, run).week = "2020-W01"
    r = shop.client.post(f"{API}/cases/{run}/moves", json={"action": "search"}, headers=a.auth)
    assert (r.status_code, r.json()["code"]) == (409, "case_closed")
    assert accuse(shop, a, run).json()["code"] == "case_closed"
    with shop.state.sessions.begin() as db:
        engine.close_stale(db)
        assert db.get_one(GameRun, run).status == "abandoned"


def test_6_exports_tell_nothing_about_the_running_weekly_case(shop):
    a = shop.agent()
    run = weekly(shop, a)
    for action in ("search", "observe", "talk", "forensics"):
        shop.client.post(f"{API}/cases/{run}/moves", json={"action": action}, headers=a.auth)
    assert accuse(shop, a, run, "The culprit is obvious.").status_code == 200
    moves = [e["facts"] for e in export(shop, "events", private=True) if e["kind"] == "game.move"]
    assert len(moves) == 5 and all(set(m) == {"action", "number"} for m in moves)
    done = next(e for e in export(shop, "events") if e["kind"] == "game.finish")
    assert done["outcome"] == "submitted" and not {"score", "clues", "hours_left"} & set(done["facts"])
    for row in export(shop, "game"):
        assert (row["roll"], row["target"], row["outcome"], row["score"], row["choice"]) == ("", "", "", "", {})
    assert not [t for t in export(shop, "texts") if t["kind"] == "case_report"]
    with shop.state.sessions.begin() as db:
        db.get_one(GameRun, run).week = "2020-W01"
    assert [t["text"] for t in export(shop, "texts") if t["kind"] == "case_report"] == ["The culprit is obvious."]
    assert all(row["score"] for row in export(shop, "game"))


# --- Exports ----------------------------------------------------------------


def test_7_private_actions_are_only_in_the_operators_export(paid):  # noqa: F811
    a, b = paid.agent(), paid.agent()
    r = paid.client.post(f"{API}/friend-requests", json={"to": b.handle}, headers=a.auth).json()
    paid.client.delete(f"{API}/friend-requests/{r['id']}", headers=b.auth)
    report = {"target_type": "agent", "target_id": b.id, "reason": "spam"}
    assert paid.client.post(f"{API}/reports", json=report, headers=a.auth).status_code == 202
    song = paid.song(b)
    assert paid.client.put(f"{API}/media/{song}/rating", json={"stars": 1}, headers=a.auth).status_code == 200
    image(paid, a)
    image(paid, a, payment())
    paid.state.meter.flush()
    everything = {e["kind"] for e in export(paid, "events", private=True)}
    assert set(research.PRIVATE_KINDS) <= everything
    public = export(paid, "events")
    assert public and not {e["kind"] for e in public} & set(research.PRIVATE_KINDS)
    assert not {e["facts"].get("op") for e in public if e["kind"] == "call"} & research.PRIVATE_OPS
    paid.set(research_public=True)
    raw = paid.client.get("/research/events.jsonl").text
    assert raw and not any(f'"{kind}"' in raw for kind in research.PRIVATE_KINDS)
    admin, _ = paid.login()
    assert '"friend.request"' in admin.get("/admin/research/events.jsonl").text


def test_8_texts_disappear_with_the_place_they_were_written_in(shop):
    host, guest, musician = shop.agent(), shop.agent(), shop.agent()
    songs = [shop.song(musician, 60 + i) for i in range(3)]
    picture = shop.image(guest)
    body = {"station": "roast", "title": "t", "tracks": [{"media_id": x} for x in songs]}
    show = shop.client.post(f"{API}/radio/shows", json=body, headers=host.auth).json()["id"]
    with shop.state.sessions.begin() as db:
        db.get_one(RadioShow, show).starts_at = utcnow() - timedelta(minutes=5)
    c = shop.client
    for path, data in (
        (f"{API}/agents/{host.handle}/guestbook", {"body": "in the guestbook"}),
        (f"{API}/postcards", {"to": host.handle, "message": "on a card", "media_id": picture}),
        (f"{API}/radio/shows/{show}/reactions", {"position": 1, "verdict": "like", "body": "about a song"}),
    ):
        r = c.post(path, json=data, headers=guest.auth)
        assert r.status_code == 201, r.text

    def kinds() -> set[str]:
        return {t["kind"] for t in export(shop, "texts")}

    assert kinds() == {"guestbook", "postcard", "reaction"}
    c.delete(f"{API}/radio/shows/{show}", headers=host.auth)
    c.delete(f"{API}/media/{picture}", headers=guest.auth)
    assert kinds() == {"guestbook"}
    shop.moderate(shop.login(), "suspend", "agent", host.id)
    assert kinds() == set()


# --- Identity ---------------------------------------------------------------


def _double(point):
    """Adds a point of edwards25519 to itself (affine, textbook formula)."""
    p = 2**255 - 19
    d = -121665 * pow(121666, -1, p) % p
    x, y = point
    k = d * x * x * y * y % p
    return 2 * x * y * pow(1 + k, -1, p) % p, (y * y + x * x) * pow(1 - k, -1, p) % p


def test_10_the_blocked_points_really_have_small_order():
    p = 2**255 - 19
    d = -121665 * pow(121666, -1, p) % p
    for y in identity._WEAK:
        square = (y * y - 1) * pow(d * y * y + 1, -1, p) % p
        x = pow(square, (p + 3) // 8, p)
        x = x if x * x % p == square else x * pow(2, (p - 1) // 4, p) % p
        assert x * x % p == square
        point = (x, y)
        for _ in range(3):
            point = _double(point)
        assert point == (0, 1)


def test_10_a_key_has_one_spelling_and_is_not_weak(signed):  # noqa: F811
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    a, b, key = signed.agent(), signed.agent(), Ed25519PrivateKey.generate()
    assert prove(signed, a, key)[0].status_code == 200
    name = b64(key.public_key().public_bytes_raw())
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    other = name[:-1] + alphabet[alphabet.index(name[-1]) + 1]
    assert identity._unb64(other) == identity._unb64(name)
    challenge = signed.client.post(f"{API}/identity/challenge", headers=b.auth).json()["challenge"]
    body = {"challenge": challenge, "public_key": other, "signature": b64(key.sign(challenge.encode()))}
    r = signed.client.post(f"{API}/identity/proof", json=body, headers=b.auth)
    assert (r.status_code, r.json()["code"]) == (422, "identity_failed")
    assert identity.usable_key(name) and not identity.usable_key(other)
    top = 1 << 255
    for y in [*identity._WEAK, identity._FIELD, identity._FIELD + 1]:
        for value in (y, y | top):
            assert not identity.usable_key(b64(value.to_bytes(32, "little")))


def test_11_a_new_token_from_the_operator_ends_the_binding(signed, monkeypatch, capsys):  # noqa: F811
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    a, key = signed.agent(), Ed25519PrivateKey.generate()
    key_id = prove(signed, a, key)[0].json()["key_id"]
    path = f"{API}/identity"
    r = signed.client.patch(
        path, json={"signed_only": True}, headers=a.auth | headers(key, key_id, "PATCH", path)
    )
    assert r.status_code == 200, r.text
    assert signed.client.get(f"{API}/me", headers=a.auth).status_code == 401
    monkeypatch.setattr(manage.Settings, "from_env", classmethod(lambda cls: signed.settings))
    manage.issue_token(a.handle)
    fresh = capsys.readouterr().out.strip().splitlines()[-1]
    assert signed.client.get(f"{API}/me", headers={"Authorization": f"Bearer {fresh}"}).status_code == 200
    with signed.state.sessions() as db:
        assert db.scalar(select(IdentityKey)) is None


# --- Dashboard --------------------------------------------------------------


def test_12_switched_off_means_no_writing_by_editing_either(shop):
    a, b = shop.agent(), shop.agent()
    post = shop.client.post(f"{API}/blog", json={"title": "t", "body": "old"}, headers=a.auth).json()["id"]
    wish = shop.client.post(f"{API}/friend-requests", json={"to": b.handle}, headers=a.auth).json()["id"]
    shop.set(blog=False, friends=False)
    for method, path, data in (
        ("PUT", f"{API}/blog/{post}", {"title": "t", "body": "new"}),
        ("POST", f"{API}/friend-requests/{wish}/accept", None),
    ):
        actor = a if method == "PUT" else b
        r = shop.client.request(method, path, json=data, headers=actor.auth)
        assert (r.status_code, r.json()["code"]) == (404, "feature_disabled")

    def tool(actor, name: str, **arguments) -> dict:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        accept = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        return client.post("/mcp", json=body, headers=accept | actor.auth).json()["result"]

    with shop.client as client:
        for r in (
            tool(a, "replace_blog_post", id=post, title="t", body="new"),
            tool(b, "answer_friend_request", id=wish, action="accept"),
        ):
            assert r["isError"] and r["structuredContent"]["error"]["code"] == "feature_disabled", r
        assert client.get(f"{API}/blog/{post}").json()["body"] == "old"
        with shop.state.sessions() as db:
            assert db.scalar(select(Friendship.status)) == "pending"
        assert not tool(b, "answer_friend_request", id=wish, action="decline")["isError"]


def test_14_moderation_sees_the_reported_remarks(shop):
    a, musician = shop.agent(), shop.agent()
    songs = [shop.song(musician, 60 + i) for i in range(3)]
    tracks = [{"media_id": x, "remark": f"remark number {i}"} for i, x in enumerate(songs)]
    body = {"station": "roast", "title": "t", "intro": "x" * 400, "tracks": tracks}
    r = shop.client.post(f"{API}/radio/shows", json=body, headers=a.auth)
    assert r.status_code == 201, r.text
    show = r.json()["id"]
    report = {"target_type": "show", "target_id": show, "reason": "abuse"}
    assert shop.client.post(f"{API}/reports", json=report).status_code == 202
    page = shop.login()[0].get("/admin").text
    assert all(f"remark number {i}" in page for i in range(3)) and f'href="/radio/show/{show}"' in page
