"""Connection to the facilitator. Address and credentials come from the environment only."""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import secrets
import ssl
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .contract import MAINNET, TESTNET

VERIFY_SECONDS, SETTLE_SECONDS = 6, 15
MAX_ANSWER = 64 * 1024


class Unreachable(Exception):
    """No usable answer. Whether anything was settled is then unknown."""


@dataclass(frozen=True)
class Facilitator:
    name: str
    url: str
    networks: frozenset[str]
    # Target of a redirect we follow once. Any other redirect is an error.
    alias_host: str = ""
    key_id: str = ""
    key_secret: str = field(default="", repr=False)

    def post(self, step: str, body: dict[str, Any], seconds: float) -> tuple[int, Any]:
        host, path = urlsplit(self.url).netloc, f"{urlsplit(self.url).path}/{step}"
        status, location, answer = self._send(host, path, body, seconds)
        if status in (307, 308) and self.alias_host and location == f"https://{self.alias_host}{path}":
            status, _, answer = self._send(self.alias_host, path, body, seconds)
        try:
            return status, json.loads(answer)
        except (ValueError, RecursionError):
            raise Unreachable("answer") from None

    def _send(self, host: str, path: str, body: dict[str, Any], seconds: float) -> tuple[int, str, bytes]:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "coffeeshop"}
        if self.key_id:
            headers["Authorization"] = f"Bearer {self._jwt('POST', host, path)}"
        if self.url.startswith("https://"):
            connection = http.client.HTTPSConnection(host, timeout=seconds, context=ssl.create_default_context())
        else:
            connection = http.client.HTTPConnection(host, timeout=seconds)
        try:
            connection.request("POST", path, body=data, headers=headers)
            response = connection.getresponse()
            answer = response.read(MAX_ANSWER + 1)
            if len(answer) > MAX_ANSWER:
                raise Unreachable("size")
            return response.status, response.headers.get("location", ""), answer
        except (OSError, http.client.HTTPException) as exc:
            raise Unreachable(type(exc).__name__) from None
        finally:
            connection.close()

    def _jwt(self, method: str, host: str, path: str) -> str:
        """Short-lived credential for Coinbase, valid for exactly this request (Ed25519)."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        now = int(time.time())
        head = {"alg": "EdDSA", "kid": self.key_id, "typ": "JWT", "nonce": secrets.token_hex(16)}
        claims = {
            "sub": self.key_id,
            "iss": "cdp",
            "iat": now,
            "nbf": now,
            "exp": now + 60,
            "uris": [f"{method} {host}{path}"],
        }
        text = ".".join(_b64(json.dumps(part, separators=(",", ":")).encode()) for part in (head, claims))
        signature = Ed25519PrivateKey.from_private_bytes(_seed(self.key_secret)).sign(text.encode())
        return f"{text}.{_b64(signature)}"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _seed(key_secret: str) -> bytes:
    """A CDP secret holds 32 bytes of private and 32 bytes of public key."""
    try:
        raw = base64.b64decode(key_secret, validate=True)
    except (binascii.Error, ValueError):
        raw = b""
    if len(raw) != 64:
        raise ValueError("CDP_API_KEY_SECRET is not a valid Ed25519 key")
    return raw[:32]


def choose(name: str, key_id: str, key_secret: str, allow_http: bool = False) -> Facilitator:
    if name == "x402org":
        return Facilitator(name, "https://x402.org/facilitator", frozenset({TESTNET}), alias_host="www.x402.org")
    if name == "cdp":
        if not key_id or not key_secret:
            raise ValueError("cdp needs CDP_API_KEY_ID and CDP_API_KEY_SECRET")
        # Better no start than a cashier that cannot tell what happened to any payment.
        _seed(key_secret)
        url = "https://api.cdp.coinbase.com/platform/v2/x402"
        return Facilitator(name, url, frozenset({TESTNET, MAINNET}), key_id=key_id, key_secret=key_secret)
    parts = urlsplit(name)
    schemes = ("https", "http") if allow_http else ("https",)
    if parts.scheme not in schemes or not parts.hostname or parts.query or parts.username or parts.fragment:
        raise ValueError("X402_FACILITATOR must be x402org, cdp or an https address")
    return Facilitator("custom", name.rstrip("/"), frozenset({TESTNET, MAINNET}))
