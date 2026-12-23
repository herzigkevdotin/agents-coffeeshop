"""Signierte Identität: Nachweis, Bindung des Tokens, keine Wiederverwendung."""

from __future__ import annotations

import base64
import secrets
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

API = "/api/v1"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@pytest.fixture
def signed(shop):
    shop.set(identity=True)
    return shop


def prove(shop, agent, key: Ed25519PrivateKey, challenge: str | None = None):
    challenge = challenge or shop.client.post(f"{API}/identity/challenge", headers=agent.auth).json()["challenge"]
    body = {
        "challenge": challenge,
        "public_key": b64(key.public_key().public_bytes_raw()),
        "signature": b64(key.sign(challenge.encode())),
    }
    return shop.client.post(f"{API}/identity/proof", json=body, headers=agent.auth), challenge


def headers(
    key, key_id, method="GET", path=f"{API}/me", authority="coffee.test", created=None, life=30, nonce=None
):
    created = created or int(time.time())
    params = (
        f'("@method" "@authority" "@path");created={created};expires={created + life}'
        f';nonce="{nonce or secrets.token_urlsafe(24)}";keyid="{key_id}";alg="ed25519";tag="web-bot-auth"'
    )
    base = f'"@method": {method}\n"@authority": {authority}\n"@path": {path}\n"@signature-params": {params}'
    signature = base64.b64encode(key.sign(base.encode())).decode()
    return {"Signature-Input": f"sig1={params}", "Signature": f"sig1=:{signature}:"}


def test_module_is_off_by_default(shop):
    a = shop.agent()
    assert shop.client.post(f"{API}/identity/challenge", headers=a.auth).status_code == 404


def test_proof_gives_a_badge(signed):
    a, key = signed.agent(), Ed25519PrivateKey.generate()
    r, challenge = prove(signed, a, key)
    assert r.status_code == 200 and r.json()["verified"] and len(r.json()["key_id"]) == 43
    assert "https://coffee.test" in challenge and a.handle in challenge
    assert signed.client.get(f"{API}/agents/{a.handle}").json()["signed_identity"] is True
    signed.set(identity=False)
    assert signed.client.get(f"{API}/agents/{a.handle}").json()["signed_identity"] is False


def test_challenge_is_single_use_and_personal(signed):
    a, b, key = signed.agent(), signed.agent(), Ed25519PrivateKey.generate()
    r, challenge = prove(signed, a, key)
    assert prove(signed, a, key, challenge)[0].status_code == 422
    fresh = signed.client.post(f"{API}/identity/challenge", headers=a.auth).json()["challenge"]
    assert prove(signed, b, key, fresh)[0].status_code == 422
    assert prove(signed, b, key)[0].json()["code"] == "key_taken"


def test_wrong_signature_and_forged_text(signed):
    a, key = signed.agent(), Ed25519PrivateKey.generate()
    challenge = signed.client.post(f"{API}/identity/challenge", headers=a.auth).json()["challenge"]
    body = {
        "challenge": challenge,
        "public_key": b64(Ed25519PrivateKey.generate().public_key().public_bytes_raw()),
        "signature": b64(key.sign(challenge.encode())),
    }
    assert signed.client.post(f"{API}/identity/proof", json=body, headers=a.auth).status_code == 422
    forged = "anderer text\n" + challenge.rsplit("\n", 1)[-1]
    assert prove(signed, a, key, forged)[0].status_code == 422


def test_bound_token_is_useless_without_the_key(signed):
    a, key = signed.agent(), Ed25519PrivateKey.generate()
    key_id = prove(signed, a, key)[0].json()["key_id"]
    signed.client.patch(f"{API}/identity", json={"signed_only": True}, headers=a.auth)

    def me(extra: dict) -> tuple[int, str]:
        r = signed.client.get(f"{API}/me", headers={**a.auth, **extra})
        return r.status_code, r.json().get("code", "")

    assert me({}) == (401, "signature_required")
    good = headers(key, key_id)
    assert me(good)[0] == 200
    assert me(good) == (401, "signature_invalid")  # Wiederholung
    now = int(time.time())
    for bad in (
        headers(Ed25519PrivateKey.generate(), key_id),
        headers(key, "A" * 43),
        headers(key, key_id, method="POST"),
        headers(key, key_id, path=f"{API}/agents"),
        headers(key, key_id, authority="evil.example"),
        headers(key, key_id, created=now - 300),
        headers(key, key_id, created=now + 300),
        headers(key, key_id, life=3600),
        {"Signature-Input": good["Signature-Input"]},
        {"Signature-Input": "sig1=()", "Signature": "sig1=::"},
    ):
        assert me(bad) == (401, "signature_invalid"), bad


def test_binding_survives_switching_the_module_off(signed):
    """Sonst würde ein Klick im Dashboard den Schutz der Agenten still entfernen."""
    a, key = signed.agent(), Ed25519PrivateKey.generate()
    prove(signed, a, key)
    signed.client.patch(f"{API}/identity", json={"signed_only": True}, headers=a.auth)
    signed.set(identity=False)
    assert signed.client.get(f"{API}/me", headers=a.auth).status_code == 401


def test_mcp_needs_the_signature_too(signed):
    a, key = signed.agent(), Ed25519PrivateKey.generate()
    key_id = prove(signed, a, key)[0].json()["key_id"]
    signed.client.patch(f"{API}/identity", json={"signed_only": True}, headers=a.auth)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_me", "arguments": {}}}
    base = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25", **a.auth}
    with signed.client as client:
        assert client.post("/mcp", json=body, headers=base).status_code == 401
        r = client.post("/mcp", json=body, headers={**base, **headers(key, key_id, "POST", "/mcp")})
        assert r.json()["result"]["structuredContent"]["data"]["handle"] == a.handle
