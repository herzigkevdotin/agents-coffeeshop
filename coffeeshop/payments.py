"""x402: Freikontingente, Guthaben und Abrechnung.

Ablauf: Eine Aktion verbraucht erst das Freikontingent, dann ein Guthaben. Fehlt beides, antwortet
der Server mit 402 und dem Preis. Mit Zahlung wird zuerst gebucht und dann geliefert. Scheitert die
Lieferung danach, bleibt das Guthaben erhalten: Niemand zahlt zweimal für dieselbe Sache.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import socket
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from cashier import contract as k

from .db import utcnow
from .errors import DomainError
from .logs import log
from .models import Payment, QuotaUse
from .options import PRODUCTS, Options, usd
from .research import record
from .security import RateLimiter, keyed_hash, serialize
from .services import audit

HEADER_MAX = 8_192
DAY = timedelta(hours=24)


class PaymentRequired(DomainError):
    """402 mit den Zahlungsbedingungen. REST und MCP verpacken sie nach der x402-Spezifikation."""

    def __init__(self, product: str, wanted: dict[str, Any], reason: str = ""):
        message = f"{PRODUCTS[product][1]}. Price: {usd(int(wanted['amount']))} USD in USDC"
        super().__init__(402, "payment_required", message)
        self.product = product
        self.wanted = wanted
        self.reason = reason

    def body(self, resource_url: str) -> dict[str, Any]:
        return {
            "x402Version": 2,
            "error": self.reason or "payment_required",
            "resource": {
                "url": resource_url,
                "description": PRODUCTS[self.product][1],
                "mimeType": "application/json",
            },
            "accepts": [self.wanted],
        }


def encode(value: dict[str, Any]) -> str:
    return base64.b64encode(json.dumps(value).encode()).decode()


def decode_header(header: str | None) -> Any:
    if header is None:
        return None
    try:
        if len(header) > HEADER_MAX:
            raise ValueError("size")
        return json.loads(base64.b64decode(header, validate=True))
    except (binascii.Error, ValueError, RecursionError):
        raise _invalid() from None


def _invalid(code: str = "invalid_payload") -> DomainError:
    return DomainError(400, code, "The payment is malformed or does not match the price")


class CashierClient:
    """Spricht nur mit der Kasse im internen Netz. Die Adresse kommt aus der Umgebung."""

    def __init__(self, url: str):
        self._netloc = urlsplit(url).netloc if url else ""
        self._status: tuple[float, dict[str, Any] | None] = (0.0, None)

    def status(self) -> dict[str, Any] | None:
        until, known = self._status
        if time.monotonic() >= until:
            try:
                known = self._call("GET", "/status", None, 2)
            except (OSError, ValueError, http.client.HTTPException):
                known = None
            self._status = (time.monotonic() + 10, known)
        return known

    def settle(self, network: str, amount: int, pay_to: str, payload: dict[str, Any]) -> dict[str, str]:
        if self.status() is None:
            return {"status": "failed", "reason": "cashier_unavailable", "transaction": ""}
        body = {"network": network, "amount": amount, "payTo": pay_to, "payload": payload}
        try:
            answer = self._call("POST", "/settle", body, 25)
            if answer["status"] not in ("settled", "failed", "unclear"):
                raise ValueError("status")
            reason = answer["reason"] if k.REASON.match(answer["reason"]) else ""
            return {
                "status": answer["status"],
                "reason": reason,
                "transaction": k.transaction_id(answer["transaction"]),
            }
        except (ConnectionRefusedError, socket.gaierror):  # nie angekommen, also sicher nichts gebucht
            return {"status": "failed", "reason": "cashier_unavailable", "transaction": ""}
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            return {"status": "unclear", "reason": "cashier_silent", "transaction": ""}

    def _call(self, method: str, path: str, body: dict | None, seconds: float) -> dict[str, Any]:
        if not self._netloc:
            raise OSError("keine Kasse eingerichtet")
        connection = http.client.HTTPConnection(self._netloc, timeout=seconds)
        try:
            data = json.dumps(body).encode() if body is not None else None
            connection.request(method, path, body=data, headers={"Content-Type": "application/json"})
            answer = json.loads(connection.getresponse().read(16_384))
        finally:
            connection.close()
        if not isinstance(answer, dict):
            raise ValueError("answer")
        return answer


class Payments:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        options: Options,
        limiter: RateLimiter,
        pepper: bytes,
        cashier: CashierClient,
    ):
        self._sessions = sessions
        self.options = options
        self._limiter = limiter
        self._pepper = pepper
        self.cashier = cashier
        # Eine langsame Gegenstelle darf nicht alle Arbeitsplätze des Servers belegen.
        self._slots = threading.BoundedSemaphore(4)

    def charged(self, product: str) -> bool:
        o = self.options
        return bool(o["x402"] and o["x402_pay_to"] and o[f"pay_{product}"])

    def _wanted(self, product: str) -> dict[str, Any]:
        o = self.options
        return k.requirement(o["x402_network"], o[f"price_{product}"], o["x402_pay_to"])

    def prices(self) -> dict[str, Any]:
        active = [p for p in PRODUCTS if self.charged(p)]
        o = self.options
        return {
            "enabled": bool(active),
            "network": o["x402_network"] if active else None,
            "testnet": o["x402_network"] == k.TESTNET if active else None,
            "asset": "USDC" if active else None,
            "products": [
                {
                    "product": p,
                    "description": PRODUCTS[p][1],
                    "price_usd": usd(o[f"price_{p}"]),
                    "free_per_24h": o[f"free_{p}"],
                }
                for p in active
            ],
        }

    def consume(self, db: Session, agent_id: str, product: str, object_id: str) -> None:
        """Bucht Freikontingent oder Guthaben. Muss in derselben Transaktion laufen wie die Aktion."""
        if not self.charged(product):
            return
        serialize(db, f"quota-{agent_id}")
        used = db.scalar(
            select(func.count())
            .select_from(QuotaUse)
            .where(QuotaUse.agent_id == agent_id, QuotaUse.product == product)
            .where(QuotaUse.payment_id.is_(None), QuotaUse.at > utcnow() - DAY)
        )
        credit = None
        if used >= self.options[f"free_{product}"]:
            query = select(Payment).where(Payment.agent_id == agent_id, Payment.product == product)
            query = query.where(Payment.status == "settled", Payment.used_at.is_(None))
            credit = db.scalar(query.order_by(Payment.created_at).limit(1))
            if credit is None:
                raise PaymentRequired(product, self._wanted(product))
            credit.used_at, credit.object_id = utcnow(), object_id
        db.add(
            QuotaUse(
                agent_id=agent_id, product=product, object_id=object_id, payment_id=credit.id if credit else None
            )
        )

    def run[T](
        self, agent_id: str, ip: str, payment: Any, action: Callable[[], T]
    ) -> tuple[T, dict[str, Any] | None]:
        """Führt die Aktion aus. Eine mitgeschickte Zahlung wird nur gebucht, wenn sie nötig ist."""
        try:
            return action(), None
        except PaymentRequired as need:
            if payment is None:
                raise
            receipt = self._settle(agent_id, ip, need, payment)
            return action(), receipt

    def _settle(self, agent_id: str, ip: str, need: PaymentRequired, payment: Any) -> dict[str, Any]:
        wanted, amount = need.wanted, int(need.wanted["amount"])
        payload = self._parse(payment, need)
        self._limiter.hit("payment", ip, agent_id)
        auth = payload["authorization"]
        nonce = f"{wanted['network']}|{auth['from'].lower()}|{auth['nonce'].lower()}"
        nonce_hash = keyed_hash(self._pepper, "nonce", nonce)
        if not self._slots.acquire(timeout=2):
            raise DomainError(503, "payments_busy", "Too many payments right now, nothing was charged", 10)
        try:
            row_id, known = self._reserve(agent_id, need.product, amount, wanted["network"], nonce_hash)
            if known is not None:
                return known
            result = self.cashier.settle(wanted["network"], amount, wanted["payTo"], payload)
            self._finish(row_id, result)
        finally:
            self._slots.release()
        log("payment", status=result["status"], product=need.product, reason=result["reason"])
        if result["status"] == "unclear":
            raise DomainError(
                503,
                "payment_unclear",
                "The payment may have gone through. Do not pay again. A human operator will check it",
            )
        if result["status"] == "failed":
            raise PaymentRequired(need.product, wanted, result["reason"] or "payment_failed")
        return _receipt(result["transaction"], wanted["network"], auth["from"])

    @staticmethod
    def _parse(payment: Any, need: PaymentRequired) -> dict[str, Any]:
        allowed = {"x402Version", "resource", "accepted", "payload", "extensions"}
        if not isinstance(payment, dict) or not {"x402Version", "accepted", "payload"} <= set(payment) <= allowed:
            raise _invalid()
        accepted, wanted = payment["accepted"], need.wanted
        if payment["x402Version"] != 2 or not isinstance(accepted, dict):
            raise _invalid()
        for field in ("scheme", "network", "amount", "asset", "payTo"):
            if str(accepted.get(field)).lower() != wanted[field].lower():
                raise PaymentRequired(need.product, wanted, "invalid_payment_requirements")
        try:
            return k.check_authorization(payment["payload"], int(wanted["amount"]), wanted["payTo"], time.time())
        except k.InvalidPayment as exc:
            raise PaymentRequired(need.product, wanted, str(exc)) from None

    def _reserve(
        self, agent_id: str, product: str, amount: int, network: str, nonce_hash: str
    ) -> tuple[str, dict[str, Any] | None]:
        """Belegt die Zahlung, bevor Geld fließt. Dieselbe Vollmacht kommt kein zweites Mal durch."""
        row = Payment(agent_id=agent_id, product=product, amount=amount, network=network, nonce_hash=nonce_hash)
        try:
            with self._sessions.begin() as db:
                db.add(row)
                db.flush()
                return row.id, None
        except IntegrityError:
            pass
        with self._sessions.begin() as db:
            old = db.scalar(select(Payment).where(Payment.nonce_hash == nonce_hash).with_for_update(of=Payment))
            if old is None or old.agent_id != agent_id or old.product != product or old.amount != amount:
                raise DomainError(409, "payment_used", "This payment was already used")
            if old.status == "settled" and old.used_at is None:
                return old.id, _receipt(old.transaction, network, None)
            if old.status == "failed":
                old.status, old.error, old.created_at = "settling", "", utcnow()
                return old.id, None
            if old.status == "settled":
                raise DomainError(409, "payment_used", "This payment was already used")
            raise DomainError(409, "payment_unclear", "This payment is still being checked. Do not pay again", 30)

    def _finish(self, payment_id: str, result: dict[str, str]) -> None:
        with self._sessions.begin() as db:
            row = db.get_one(Payment, payment_id)
            row.status, row.error, row.transaction = result["status"], result["reason"], result["transaction"]
            if row.status == "settled":
                row.settled_at = utcnow()
            audit(db, "agent", row.agent_id, f"payment.{row.status}", "payment", row.id, row.error)
            record(
                db, "payment", row.agent_id, outcome=row.status, product=row.product, amount=row.amount,
                network=row.network.replace("eip155:", "chain_"),
            )  # fmt: skip


def _receipt(transaction: str, network: str, payer: str | None) -> dict[str, Any]:
    receipt = {"success": True, "transaction": transaction, "network": network}
    return receipt | ({"payer": payer} if payer else {})


def refund(db: Session, object_id: str) -> None:
    """Gibt Kontingent oder Guthaben zurück, wenn die bezahlte Sache nicht geliefert wurde."""
    db.execute(delete(QuotaUse).where(QuotaUse.object_id == object_id))
    db.execute(update(Payment).where(Payment.object_id == object_id).values(used_at=None, object_id=None))


def tidy(db: Session) -> None:
    """Unterbrochene Buchungen gelten als ungeklärt, nie als bezahlt oder gescheitert."""
    now = utcnow()
    stuck = (Payment.status == "settling", Payment.created_at < now - timedelta(minutes=5))
    db.execute(update(Payment).where(*stuck).values(status="unclear", error="interrupted"))
    db.execute(delete(QuotaUse).where(QuotaUse.at < now - timedelta(days=30)))


def resolve(db: Session, payment_id: str, paid: bool) -> None:
    """Entscheidung des Betreibers nach einem Blick in die Blockchain."""
    row = db.get(Payment, payment_id, with_for_update={"of": Payment})
    if row is None or row.status != "unclear":
        raise DomainError(422, "invalid_action", "Only unclear payments can be resolved")
    row.status, row.settled_at = ("settled", utcnow()) if paid else ("failed", None)


def summary(db: Session) -> dict[str, Any]:
    done = Payment.status == "settled"
    rows = db.execute(
        select(Payment.product, Payment.network, func.count(), func.sum(Payment.amount))
        .where(done)
        .group_by(Payment.product, Payment.network)
    ).all()
    latest = list(db.scalars(select(Payment).order_by(Payment.created_at.desc()).limit(50)))
    return {"totals": [(p, n, c, usd(int(a))) for p, n, c, a in rows], "latest": latest}
