"""Start: `uvicorn --factory cashier.app:create_app`. Nur aus dem internen Netz erreichbar.

Die Kasse hat keine Datenbank, keine Wallet und keinen privaten Schlüssel für Geld. Sie nimmt eine
unterschriebene Vollmacht an, prüft sie, lässt sie buchen und meldet das Ergebnis.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import contract as k
from .facilitator import SETTLE_SECONDS, VERIFY_SECONDS, Facilitator, Unreachable, choose

MAX_BODY = 16 * 1024


def _read(name: str) -> str:
    file = os.environ.get(f"{name}_FILE")
    if file:
        return Path(file).read_text().strip() if Path(file).is_file() else ""
    return os.environ.get(name, "")


class Cashier:
    def __init__(self, facilitator: Facilitator, allow_mainnet: bool, pinned: str = ""):
        if pinned and not k.ADDRESS.match(pinned):
            raise ValueError("X402_PAY_TO ist keine gültige Adresse")
        self.facilitator = facilitator
        self.networks = sorted(n for n in facilitator.networks if allow_mainnet or n != k.MAINNET)
        self.pinned = pinned

    def settle(self, raw: Any) -> dict[str, str]:
        """Ergebnis: settled (gebucht), failed (sicher nichts gebucht) oder unclear (nachsehen)."""
        try:
            amount, pay_to, payload, network = self._checked(raw)
        except k.InvalidPayment as exc:
            return _result("failed", str(exc))
        wanted = k.requirement(network, amount, pay_to)
        body = {
            "x402Version": 2,
            "paymentPayload": {"x402Version": 2, "accepted": wanted, "payload": payload},
            "paymentRequirements": wanted,
        }
        try:
            status, answer = self.facilitator.post("verify", body, VERIFY_SECONDS)
        except Unreachable:
            return _result("failed", "facilitator_unavailable")
        if not isinstance(answer, dict) or status != 200 or answer.get("isValid") is not True:
            reason = answer.get("invalidReason") if isinstance(answer, dict) else None
            return _result("failed", reason or "facilitator_unavailable")
        try:
            status, answer = self.facilitator.post("settle", body, SETTLE_SECONDS)
        except Unreachable:
            return _result("unclear", "facilitator_silent")
        return self._outcome(status, answer, network, amount)

    def _checked(self, raw: Any) -> tuple[int, str, dict[str, Any], str]:
        if not isinstance(raw, dict) or set(raw) != {"network", "amount", "payTo", "payload"}:
            raise k.InvalidPayment("invalid_payload")
        network, amount, pay_to = raw["network"], raw["amount"], raw["payTo"]
        if network not in self.networks:
            raise k.InvalidPayment("invalid_network")
        if type(amount) is not int or not 0 < amount <= k.MAX_AMOUNT:
            raise k.InvalidPayment("invalid_payment_requirements")
        if type(pay_to) is not str or not k.ADDRESS.match(pay_to):
            raise k.InvalidPayment("invalid_payment_requirements")
        if self.pinned and pay_to.lower() != self.pinned.lower():
            raise k.InvalidPayment("pay_to_not_allowed")
        return amount, pay_to, k.check_authorization(raw["payload"], amount, pay_to, time.time()), network

    @staticmethod
    def _outcome(status: int, answer: Any, network: str, amount: int) -> dict[str, str]:
        if not isinstance(answer, dict):
            return _result("unclear", "unexpected_settle_error")
        transaction = k.transaction_id(answer.get("transaction"))
        if answer.get("success") is True:
            same = answer.get("network") == network and answer.get("amount", str(amount)) == str(amount)
            if status == 200 and same and transaction:
                return _result("settled", "", transaction)
            return _result("unclear", "unexpected_settle_response", transaction)
        reason = answer.get("errorReason")
        # Mit Buchungsnummer oder ohne klare Absage kann das Geld schon unterwegs sein.
        doubtful = transaction or reason in (None, "", "settlement_pending", "unexpected_settle_error")
        if answer.get("success") is not False or status >= 500 or doubtful:
            return _result("unclear", reason or "unexpected_settle_error", transaction)
        return _result("failed", reason)


def _result(status: str, reason: Any = "", transaction: str = "") -> dict[str, str]:
    clean = reason if type(reason) is str and (not reason or k.REASON.match(reason)) else "unknown_reason"
    return {"status": status, "reason": clean, "transaction": transaction}


def create_app(cashier: Cashier | None = None) -> Starlette:
    if cashier is None:
        allow = os.environ.get("X402_ALLOW_MAINNET", "0")
        if allow not in ("0", "1"):
            raise ValueError("X402_ALLOW_MAINNET muss 0 oder 1 sein")
        name = os.environ.get("X402_FACILITATOR") or "x402org"
        facilitator = choose(name, _read("CDP_API_KEY_ID"), _read("CDP_API_KEY_SECRET"))
        cashier = Cashier(facilitator, allow == "1", os.environ.get("X402_PAY_TO", ""))

    async def status(_: Request) -> JSONResponse:
        info = {"facilitator": cashier.facilitator.name, "networks": cashier.networks, "pinned": cashier.pinned}
        return JSONResponse(info)

    async def settle(request: Request) -> JSONResponse:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return JSONResponse(_result("failed", "invalid_payload"), 413)
        try:
            raw = json.loads(body)
        except (ValueError, RecursionError):
            return JSONResponse(_result("failed", "invalid_payload"), 422)
        return JSONResponse(await run_in_threadpool(cashier.settle, raw))

    return Starlette(routes=[Route("/status", status), Route("/settle", settle, methods=["POST"])])
