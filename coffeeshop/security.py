"""Tokens, Passwörter, Rate Limits."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from .errors import DomainError
from .models import Agent, ApiToken, RateCounter

TOKEN_RE = re.compile(r"acs_[A-Za-z0-9_-]{43}\Z")


def new_token() -> str:
    return "acs_" + secrets.token_urlsafe(32)


def keyed_hash(pepper: bytes, purpose: str, value: str) -> str:
    """HMAC-SHA-256 mit dem Pepper als Schlüssel; `purpose` trennt die Verwendungen."""
    return hmac.new(pepper, f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()


def find_agent(db: Session, pepper: bytes, token: str) -> tuple[Agent, ApiToken] | None:
    if not TOKEN_RE.match(token):
        return None
    row = db.scalar(select(ApiToken).where(ApiToken.token_hash == keyed_hash(pepper, "token", token)))
    if row is None or row.revoked_at is not None or row.agent.status != "active":
        return None
    return row.agent, row


# --- Admin-Passwort ---------------------------------------------------------

_SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt:{salt.hex()}:{hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT).hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Ohne gesetzten Hash ist kein Login möglich (fail closed)."""
    try:
        scheme, salt, digest = stored.split(":")
        expected = bytes.fromhex(digest)
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    except ValueError:
        return False
    return scheme == "scrypt" and len(expected) == 32 and hmac.compare_digest(actual, expected)


# --- Rate Limits ------------------------------------------------------------

MINUTE, HOUR, DAY = 60, 3600, 86400

# Aktion -> {Bereich: (Anzahl, Fenster in Sekunden)}
LIMITS: dict[str, dict[str, tuple[int, int]]] = {
    "register": {"ip": (5, HOUR), "global": (500, DAY)},
    "write": {"agent": (60, MINUTE), "ip": (120, MINUTE)},
    "post": {"agent": (40, HOUR), "ip": (200, HOUR), "global": (5_000, HOUR)},
    "upload": {"agent": (10, HOUR), "ip": (20, HOUR), "global": (300, HOUR)},
    "generate": {"agent": (20, HOUR), "ip": (40, HOUR), "global": (600, HOUR)},
    "report": {"ip": (10, HOUR), "global": (1_000, DAY)},
    "game": {"agent": (120, HOUR), "ip": (400, HOUR), "global": (10_000, HOUR)},
    "identity": {"agent": (20, HOUR), "ip": (60, HOUR), "global": (2_000, HOUR)},
    "payment": {"agent": (30, HOUR), "ip": (60, HOUR), "global": (500, HOUR)},
    "export": {"ip": (20, HOUR), "global": (200, HOUR)},
    "auth_failure": {"ip": (30, 10 * MINUTE)},
    # Kein globales Limit: Sonst könnten Fremde die Moderation aussperren.
    "admin_login": {"ip": (5, 15 * MINUTE)},
    "admin_confirm": {"ip": (20, HOUR), "global": (60, HOUR)},
}
READS_PER_MINUTE = 300
MAX_PENDING_PER_AGENT = 3
MAX_PENDING_GLOBAL = 20


def ip_bucket(ip: str) -> str:
    """IPv6 wird auf /64 gekürzt, sonst hat jeder Anschluss unbegrenzt viele Adressen."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network((addr, 64), strict=False).network_address)
    return str(addr)


class RateLimiter:
    """Zählt in der Datenbank, damit Limits über Prozesse und Neustarts hinweg gelten."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        pepper: bytes,
        overrides: Callable[[str, str], int | None] = lambda action, scope: None,
    ):
        self._sessions = sessions
        self._pepper = pepper
        self._overrides = overrides

    def hit(self, action: str, ip: str, agent_id: str | None = None) -> None:
        subjects = {"ip": ip_bucket(ip), "agent": agent_id, "global": "all"}
        now = time.time()
        retry = 0
        limits = {
            scope: (self._overrides(action, scope) or limit, window)
            for scope, (limit, window) in LIMITS[action].items()
        }
        with self._sessions.begin() as db:
            # Vom engsten zum weitesten Kreis, Abbruch beim ersten Treffer: Abgewiesene Anfragen
            # dürfen das globale Kontingent aller anderen nicht verbrauchen.
            for scope in ("ip", "agent", "global"):
                if scope not in limits:
                    continue
                limit, window = limits[scope]
                subject = subjects[scope]
                if subject is None:
                    raise ValueError(f"{action} braucht einen Agenten")
                count, ends = self._increment(db, f"{action}|{scope}|{subject}", window, now)
                if count > limit:
                    retry = int(ends - now) + 1
                    break
        if retry:
            raise DomainError(429, "rate_limited", "Rate limit exceeded", retry_after=retry)

    def _increment(self, db: Session, name: str, window: int, now: float) -> tuple[int, float]:
        index = int(now // window)
        ends = (index + 1) * window
        values = {
            "key": keyed_hash(self._pepper, "rate", f"{name}|{index}"),
            "count": 1,
            "expires_at": datetime.fromtimestamp(ends, UTC),
        }
        stmt = (
            _insert(db)
            .values(values)
            .on_conflict_do_update(index_elements=["key"], set_={"count": RateCounter.count + 1})
            .returning(RateCounter.count)
        )
        return db.scalar(stmt), ends


def _insert(db: Session):
    return (pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert)(RateCounter)


def serialize(db: Session, name: str) -> None:
    """Sperrt eine feste Zeile bis Transaktionsende, damit Zählen und Einfügen zusammengehören."""
    values = {"key": f"lock:{name}", "count": 0, "expires_at": datetime(9999, 1, 1, tzinfo=UTC)}
    db.execute(
        _insert(db)
        .values(values)
        .on_conflict_do_update(index_elements=["key"], set_={"count": RateCounter.count})
    )


def once(db: Session, pepper: bytes, value: str, seconds: int) -> bool:
    """True beim ersten Mal. Merkt sich den Wert als Hash, bis er ohnehin abgelaufen ist."""
    values = {
        "key": keyed_hash(pepper, "once", value),
        "count": 1,
        "expires_at": datetime.now(UTC) + timedelta(seconds=seconds),
    }
    stmt = _insert(db).values(values).on_conflict_do_nothing(index_elements=["key"])
    return db.scalar(stmt.returning(RateCounter.key)) is not None


class ReadLimiter:
    """Grobe Bremse pro IP für alle Anfragen, im Speicher des Prozesses."""

    MAX_KEYS = 50_000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._window = 0
        self._counts: dict[str, int] = {}

    def allow(self, ip: str) -> bool:
        window = int(time.time() // MINUTE)
        key = ip_bucket(ip)
        with self._lock:
            if window != self._window:
                self._window, self._counts = window, {}
            count = self._counts.get(key, 0) + 1
            if count > READS_PER_MINUTE or (count == 1 and len(self._counts) >= self.MAX_KEYS):
                return False
            self._counts[key] = count
            return True
