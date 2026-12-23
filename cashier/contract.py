"""Feste Werte und Prüfungen für x402-Zahlungen, gemeinsam für Web-Dienst und Kasse.

Nur Standardbibliothek. Beide Seiten prüfen unabhängig voneinander. Unterstützt wird genau ein Weg:
Schema `exact` mit EIP-3009 und USDC auf Base oder Base Sepolia.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

TESTNET, MAINNET = "eip155:84532", "eip155:8453"
MAX_AMOUNT = 1_000_000  # 1 USD, feste Obergrenze je Zahlung
MAX_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class Asset:
    address: str
    name: str
    version: str


ASSETS = {
    TESTNET: Asset("0x036CbD53842c5426634e7929541eC2318f3dCF7e", "USDC", "2"),
    MAINNET: Asset("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "USD Coin", "2"),
}
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}\Z")
_HEX32 = re.compile(r"0x[0-9a-fA-F]{64}\Z")
_SIGNATURE = re.compile(r"0x(?:[0-9a-fA-F]{2}){65,2048}\Z")  # auch Smart-Wallets
_NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,15})\Z")
REASON = re.compile(r"[a-z0-9_]{1,80}\Z")


class InvalidPayment(ValueError):
    pass


def requirement(network: str, amount: int, pay_to: str) -> dict[str, Any]:
    asset = ASSETS[network]
    return {
        "scheme": "exact",
        "network": network,
        "amount": str(amount),
        "asset": asset.address,
        "payTo": pay_to,
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "extra": {"name": asset.name, "version": asset.version},
    }


def _exact(value: Any, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise InvalidPayment("invalid_payload")
    return value


def _match(value: Any, pattern: re.Pattern[str]) -> str:
    if type(value) is not str or not pattern.match(value):
        raise InvalidPayment("invalid_payload")
    return value


def check_authorization(raw: Any, amount: int, pay_to: str, now: float) -> dict[str, Any]:
    """Prüft die unterschriebene Vollmacht: genau dieser Betrag, dieser Empfänger, kurze Laufzeit."""
    payload = _exact(raw, {"signature", "authorization"})
    _match(payload["signature"], _SIGNATURE)
    auth = _exact(payload["authorization"], {"from", "to", "value", "validAfter", "validBefore", "nonce"})
    for field, pattern in (("from", ADDRESS), ("to", ADDRESS), ("nonce", _HEX32)):
        _match(auth[field], pattern)
    for field in ("value", "validAfter", "validBefore"):
        _match(auth[field], _NUMBER)
    if auth["to"].lower() != pay_to.lower():
        raise InvalidPayment("invalid_exact_evm_payload_recipient_mismatch")
    if int(auth["value"]) != amount:
        raise InvalidPayment("invalid_exact_evm_payload_authorization_value_mismatch")
    if int(auth["validAfter"]) > now:
        raise InvalidPayment("invalid_exact_evm_payload_authorization_valid_after")
    if int(auth["validBefore"]) < now + 6:
        raise InvalidPayment("invalid_exact_evm_payload_authorization_valid_before")
    return payload


def transaction_id(value: Any) -> str:
    return value if type(value) is str and _HEX32.match(value) else ""
