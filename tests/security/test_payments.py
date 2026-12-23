"""x402: nobody pays twice, nothing is delivered without payment, and unclear stays unclear."""

from __future__ import annotations

import base64
import json
import secrets
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sqlalchemy import select, update
from starlette.testclient import TestClient

from cashier import contract as k
from cashier.app import Cashier, create_app
from cashier.facilitator import Facilitator, Unreachable, choose
from coffeeshop.models import Media, Payment, QuotaUse
from coffeeshop.payments import CashierClient, encode, tidy
from tests.conftest import BASE, PASSWORD

API = "/api/v1"
PAY_TO = "0x" + "ab" * 20
PAYER = "0x" + "cd" * 20
IMAGE = {"motif": "robot", "colors": ["#000000", "#ffffff", "#ff0000"], "width": 128, "height": 128}


class FakeFacilitator:
    """Facilitator as a real HTTP server. Remembers every authorization like the blockchain does."""

    def __init__(self):
        self.calls: list[str] = []
        self.nonces: set[str] = set()
        self.settle_answer = None  # (status, body) or "hang up"
        self.verify_answer = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                step = self.path.rsplit("/", 1)[-1]
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                status, answer = fake.answer(step, body)
                if status == 0:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/facilitator"

    def answer(self, step: str, body: dict) -> tuple[int, object]:
        self.calls.append(step)
        assert body["x402Version"] == 2 and body["paymentPayload"]["accepted"] == body["paymentRequirements"]
        nonce = body["paymentPayload"]["payload"]["authorization"]["nonce"]
        if step == "verify":
            if self.verify_answer:
                return self.verify_answer
            if nonce in self.nonces:
                return 200, {"isValid": False, "invalidReason": "nonce_used"}
            return 200, {"isValid": True, "payer": PAYER}
        if self.settle_answer:
            return self.settle_answer
        self.nonces.add(nonce)
        network = body["paymentRequirements"]["network"]
        return 200, {"success": True, "transaction": "0x" + "1" * 64, "network": network, "payer": PAYER}


class DirectClient(CashierClient):
    """As in production, only without a network between web and cashier."""

    def __init__(self, app):
        super().__init__("http://cashier:8000")
        self._app = TestClient(app)

    def _call(self, method, path, body, seconds):
        return self._app.request(method, path, json=body).json()


@pytest.fixture
def facilitator():
    fake = FakeFacilitator()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def paid(shop, facilitator):
    cashier = Cashier(choose(facilitator.url, "", "", allow_http=True), allow_mainnet=False)
    shop.state.payments.cashier = DirectClient(create_app(cashier))
    shop.set(x402=True, x402_pay_to=PAY_TO, free_image=1)
    return shop


def payment(**changes) -> dict:
    wanted = k.requirement(k.TESTNET, 50_000, PAY_TO)
    now = int(time.time())
    authorization = {
        "from": PAYER,
        "to": PAY_TO,
        "value": "50000",
        "validAfter": str(now - 60),
        "validBefore": str(now + 60),
        "nonce": "0x" + secrets.token_hex(32),
    } | changes
    payload = {"signature": "0x" + "ee" * 65, "authorization": authorization}
    return {"x402Version": 2, "accepted": wanted, "payload": payload}


def image(shop, agent, pay: dict | None = None):
    headers = dict(agent.auth)
    if pay is not None:
        headers["PAYMENT-SIGNATURE"] = encode(pay)
    return shop.client.post(f"{API}/media/images", json=IMAGE, headers=headers)


def payments(shop) -> list[Payment]:
    with shop.state.sessions() as db:
        return list(db.scalars(select(Payment).order_by(Payment.created_at)))


def test_everything_is_free_by_default(shop):
    a = shop.agent()
    assert shop.client.get(f"{API}/prices").json()["enabled"] is False
    assert all(image(shop, a).status_code == 202 for _ in range(3))
    assert payments(shop) == []


def test_free_quota_then_402_then_paid(paid, facilitator):
    a = paid.agent()
    assert image(paid, a).status_code == 202
    r = image(paid, a)
    assert r.status_code == 402 and r.json()["code"] == "payment_required"
    terms = json.loads(base64.b64decode(r.headers["PAYMENT-REQUIRED"]))
    assert terms["x402Version"] == 2 and terms["resource"]["url"] == f"{BASE}{API}/media/images"
    assert terms["accepts"] == [k.requirement(k.TESTNET, 50_000, PAY_TO)]
    assert facilitator.calls == []
    r = image(paid, a, payment())
    assert r.status_code == 202, r.text
    receipt = json.loads(base64.b64decode(r.headers["PAYMENT-RESPONSE"]))
    assert receipt["success"] and receipt["transaction"] == "0x" + "1" * 64
    assert facilitator.calls == ["verify", "settle"]
    assert [(p.status, p.used_at is not None) for p in payments(paid)] == [("settled", True)]
    assert image(paid, a).status_code == 402
    assert image(paid, paid.agent()).status_code == 202


def test_payment_is_not_taken_while_something_is_free(paid, facilitator):
    assert image(paid, paid.agent(), payment()).status_code == 202
    assert facilitator.calls == [] and payments(paid) == []


def test_wallet_address_is_not_stored(paid):
    a = paid.agent()
    image(paid, a)
    image(paid, a, payment())
    row = payments(paid)[0]
    assert not any(PAYER in str(v) for v in vars(row).values())


def test_a_payment_works_once_and_for_one_agent(paid, facilitator):
    a, b = paid.agent(), paid.agent()
    image(paid, a), image(paid, b)
    pay = payment()
    assert image(paid, a, pay).status_code == 202
    for agent in (a, b):
        r = image(paid, agent, pay)
        assert (r.status_code, r.json()["code"]) == (409, "payment_used")
    # A different spelling of the same authorization is the same authorization.
    pay["payload"]["authorization"]["nonce"] = "0x" + pay["payload"]["authorization"]["nonce"][2:].upper()
    assert image(paid, a, pay).status_code == 409
    assert facilitator.calls.count("settle") == 1


def test_the_same_payment_in_parallel_is_settled_once(paid, facilitator):
    a = paid.agent()
    image(paid, a)
    pay = payment()
    with ThreadPoolExecutor(6) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: image(paid, a, pay), range(6)))
    assert codes.count(202) == 1, codes
    assert facilitator.calls.count("settle") == 1


def test_free_quota_holds_under_parallel_requests(paid):
    a = paid.agent()
    with ThreadPoolExecutor(6) as pool:
        codes = [r.status_code for r in pool.map(lambda _: image(paid, a), range(6))]
    assert codes.count(202) == 1 and codes.count(402) == 5, codes


@pytest.mark.parametrize(
    "change",
    [
        {"to": PAYER},
        {"value": "1"},
        {"value": "49999"},
        {"validBefore": "1000"},
        {"validAfter": "99999999999"},
    ],
)
def test_wrong_authorizations_never_reach_the_facilitator(paid, facilitator, change):
    a = paid.agent()
    image(paid, a)
    assert image(paid, a, payment(**change)).status_code == 402
    assert facilitator.calls == [] and payments(paid) == []


@pytest.mark.parametrize(
    "field,value", [("amount", "1"), ("payTo", PAYER), ("network", k.MAINNET), ("asset", PAYER)]
)
def test_client_cannot_choose_its_own_terms(paid, facilitator, field, value):
    a = paid.agent()
    image(paid, a)
    pay = payment()
    pay["accepted"][field] = value
    assert image(paid, a, pay).status_code == 402
    assert facilitator.calls == []


@pytest.mark.parametrize("header", ["%%%", "e30=", "W10=", base64.b64encode(b"[" * 5000).decode(), "A" * 9000])
def test_broken_payment_headers(paid, facilitator, header):
    a = paid.agent()
    image(paid, a)
    r = paid.client.post(f"{API}/media/images", json=IMAGE, headers={**a.auth, "PAYMENT-SIGNATURE": header})
    assert r.status_code == 400 and facilitator.calls == []


def test_rejected_payment_can_be_corrected(paid, facilitator):
    a = paid.agent()
    image(paid, a)
    facilitator.verify_answer = (200, {"isValid": False, "invalidReason": "insufficient_funds"})
    pay = payment()
    r = image(paid, a, pay)
    terms = json.loads(base64.b64decode(r.headers["PAYMENT-REQUIRED"]))
    assert r.status_code == 402 and terms["error"] == "insufficient_funds"
    facilitator.verify_answer = None
    assert image(paid, a, pay).status_code == 202


@pytest.mark.parametrize(
    "answer",
    [
        (0, None),
        (500, {"success": False, "errorReason": "boom"}),
        (200, {"success": False, "errorReason": "settlement_pending", "transaction": "0x" + "2" * 64}),
        (200, {"success": True, "transaction": "", "network": k.TESTNET}),
        (200, {"success": True, "transaction": "0x" + "2" * 64, "network": k.MAINNET}),
        (200, ["unexpected"]),
    ],
)
def test_unclear_settlement_never_charges_twice(paid, facilitator, answer):
    a = paid.agent()
    image(paid, a)
    facilitator.settle_answer = answer
    pay = payment()
    r = image(paid, a, pay)
    assert (r.status_code, r.json()["code"]) == (503, "payment_unclear")
    assert image(paid, a, pay).json()["code"] == "payment_unclear"
    assert facilitator.calls.count("settle") == 1
    row = payments(paid)[0]
    assert row.status == "unclear" and row.used_at is None
    client, csrf = paid.login()
    form = {"csrf": csrf, "payment_id": row.id, "paid": "1", "password": PASSWORD}
    r = client.post("/admin/payments/resolve", data=form, headers={"Origin": BASE})
    assert r.status_code == 303
    assert image(paid, a).status_code == 202  # The credit works without a new payment.


def test_failed_delivery_returns_the_credit(paid):
    a = paid.agent()
    image(paid, a)
    media_id = image(paid, a, payment()).json()["id"]
    with paid.state.sessions.begin() as db:
        assert db.scalar(select(QuotaUse).where(QuotaUse.object_id == media_id)) is not None
    # The worker reports an error: break the job.
    for entry in paid.state.spool.inbox.iterdir():
        if entry.name == media_id:
            (entry / "job.json").write_text("{}")
    paid.run_media()
    with paid.state.sessions() as db:
        assert db.get(Media, media_id).status == "rejected"
    assert payments(paid)[0].used_at is None
    assert image(paid, a).status_code == 202


def test_a_full_queue_does_not_cost_anything(paid, facilitator, monkeypatch):
    a = paid.agent()
    image(paid, a)
    monkeypatch.setattr("coffeeshop.media_jobs.MAX_PENDING_PER_AGENT", 1)
    assert image(paid, a, payment()).status_code == 429
    assert facilitator.calls == [] and payments(paid) == []


def test_interrupted_payment_becomes_unclear(paid):
    a = paid.agent()
    image(paid, a)
    image(paid, a, payment())
    with paid.state.sessions.begin() as db:
        db.execute(update(Payment).values(status="settling", created_at=Payment.created_at))
        tidy(db)
        assert db.scalar(select(Payment.status)) == "settling"
        old = db.scalar(select(Payment))
        old.created_at = old.created_at.replace(year=2020)
        db.flush()
        tidy(db)
        db.refresh(old)
        assert old.status == "unclear"


def test_without_cashier_nothing_is_charged(shop):
    shop.set(x402=True, x402_pay_to=PAY_TO, free_image=0)
    a = shop.agent()
    r = image(shop, a, payment())
    assert r.status_code == 402
    assert payments(shop)[0].status == "failed"


def test_mcp_follows_the_x402_transport(paid):
    a = paid.agent()
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-11-25",
        **a.auth,
    }

    def call(meta: dict | None = None) -> dict:
        params = {"name": "generate_image", "arguments": IMAGE} | ({"_meta": meta} if meta else {})
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        return client.post("/mcp", json=body, headers=headers).json()["result"]

    with paid.client as client:
        assert not call()["isError"]
        r = call()
        assert r["isError"] and r["structuredContent"]["x402Version"] == 2
        assert r["structuredContent"]["resource"]["url"] == "mcp://tool/generate_image"
        assert json.loads(r["content"][0]["text"]) == r["structuredContent"]
        r = call({"x402/payment": payment()})
        assert not r["isError"], r
        assert r["_meta"]["x402/payment-response"]["success"] is True


def test_wishes_and_datasets_can_cost_something(paid):
    a = paid.agent()
    paid.set(pay_wish=True, free_wish=0, pay_dataset=True, free_dataset=0, research_public=True)
    wish = {"station": "roast", "mood": "calm", "body": "x"}
    assert paid.client.post(f"{API}/radio/wishes", json=wish, headers=a.auth).status_code == 402
    assert paid.client.get(f"{API}/radio/wishes").json() == []
    assert paid.client.get("/research/songs.csv").status_code == 401
    assert paid.client.get("/research/songs.csv", headers=a.auth).status_code == 402


# --- Cashier ------------------------------------------------------------------


def settle(cashier: Cashier, **changes) -> dict:
    pay = payment(**changes.pop("authorization", {}))["payload"]
    return cashier.settle({"network": k.TESTNET, "amount": 50_000, "payTo": PAY_TO, "payload": pay} | changes)


def test_cashier_checks_everything_again(facilitator):
    cashier = Cashier(choose(facilitator.url, "", "", allow_http=True), allow_mainnet=False, pinned=PAY_TO)
    assert settle(cashier)["status"] == "settled"
    facilitator.calls.clear()
    for change, reason in (
        ({"network": k.MAINNET}, "invalid_network"),
        ({"amount": k.MAX_AMOUNT + 1}, "invalid_payment_requirements"),
        ({"amount": True}, "invalid_payment_requirements"),
        ({"payTo": PAYER, "authorization": {"to": PAYER}}, "pay_to_not_allowed"),
        ({"authorization": {"value": "1"}}, "invalid_exact_evm_payload_authorization_value_mismatch"),
        ({"extra": 1}, "invalid_payload"),
    ):
        assert settle(cashier, **change) == {"status": "failed", "reason": reason, "transaction": ""}
    assert facilitator.calls == []


def test_cashier_only_talks_to_known_places():
    assert choose("x402org", "", "").networks == {k.TESTNET}
    for name in ("http://169.254.169.254/x", "ftp://x", "https://user:pw@x.example", "https://x/?a=1", "", "x"):
        with pytest.raises(ValueError):
            choose(name, "", "")
    with pytest.raises(ValueError):
        choose("cdp", "", "")


def test_redirects_are_not_followed(monkeypatch):
    seen = []

    def send(self, host, path, body, seconds):
        seen.append(host)
        return 308, "https://evil.example/facilitator/verify", b"{}"

    monkeypatch.setattr(Facilitator, "_send", send)
    assert choose("x402org", "", "").post("verify", {}, 1) == (308, {})
    assert seen == ["x402.org"]


def test_coinbase_key_signs_one_request_only():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes_raw() + key.public_key().public_bytes_raw()
    f = choose("cdp", "organizations/x/apiKeys/y", base64.b64encode(raw).decode())
    assert raw.hex() not in repr(f) and base64.b64encode(raw).decode() not in repr(f)
    token = f._jwt("POST", "api.cdp.coinbase.com", "/platform/v2/x402/verify")
    head, claims, signature = token.split(".")

    def decode(part: str) -> bytes:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    key.public_key().verify(decode(signature), f"{head}.{claims}".encode())
    data = json.loads(decode(claims))
    assert data["uris"] == ["POST api.cdp.coinbase.com/platform/v2/x402/verify"]
    assert data["exp"] - data["iat"] <= 120


def test_silent_facilitator_is_unreachable():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(Unreachable):
        choose(f"http://127.0.0.1:{port}/f", "", "", allow_http=True).post("verify", {}, 1)


# --- Dashboard --------------------------------------------------------------


def x402_form(shop, csrf: str, **changes) -> dict:
    from coffeeshop.options import OPTIONS

    values = shop.state.options.all()
    form = {key: o.shown(values[key]) for key, o in OPTIONS.items() if o.group == "x402" and o.kind != "flag"}
    form |= {"csrf": csrf, "password": PASSWORD, "x402": "1", "pay_image": "1", "x402_pay_to": PAY_TO}
    return {k: v for k, v in (form | changes).items() if v is not None}


def test_x402_settings_need_password_and_a_running_cashier(shop, facilitator):
    client, csrf = shop.login()

    def save(**changes):
        return client.post(
            "/admin/settings/x402", data=x402_form(shop, csrf, **changes), headers={"Origin": BASE}
        )

    assert "cashier is not running" in save().text
    cashier = Cashier(choose(facilitator.url, "", "", allow_http=True), allow_mainnet=False)
    shop.state.payments.cashier = DirectClient(create_app(cashier))
    assert "password is wrong" in save(password="wrong").text
    assert save(x402_network=k.MAINNET).status_code == 422
    assert save(x402_pay_to="").status_code == 422
    assert save(price_image="2").status_code == 422
    assert shop.state.options["x402"] is False
    assert save(price_image="0,07").status_code == 303
    assert shop.state.options["x402"] is True and shop.state.options["price_image"] == 70_000
