"""Tokens, passwords, rate limits."""

from __future__ import annotations

import base64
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
    """HMAC-SHA-256 with the pepper as key; `purpose` separates the uses."""
    return hmac.new(pepper, f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()


def find_agent(db: Session, pepper: bytes, token: str) -> tuple[Agent, ApiToken] | None:
    if not TOKEN_RE.match(token):
        return None
    row = db.scalar(select(ApiToken).where(ApiToken.token_hash == keyed_hash(pepper, "token", token)))
    if row is None or row.revoked_at is not None or row.agent.status != "active":
        return None
    return row.agent, row


# --- Admin password ---------------------------------------------------------

_SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt:{salt.hex()}:{hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT).hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Without a configured hash no login is possible (fail closed)."""
    try:
        scheme, salt, digest = stored.split(":")
        expected = bytes.fromhex(digest)
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    except ValueError:
        return False
    return scheme == "scrypt" and len(expected) == 32 and hmac.compare_digest(actual, expected)


# --- Second factor (TOTP, RFC 6238) ------------------------------------------

TOTP_STEP = 30


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def totp(secret: str, step: int) -> str:
    # Authenticator apps expect SHA-1 here. HMAC does not need collision resistance.
    digest = hmac.new(
        base64.b32decode(secret + "=" * (-len(secret) % 8)), step.to_bytes(8, "big"), "sha1"
    ).digest()
    offset = digest[-1] & 15
    return f"{(int.from_bytes(digest[offset : offset + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_step(secret: str, code: str, now: float | None = None) -> int | None:
    """The time step the code belongs to, or None. One step of clock drift in each direction is fine."""
    current = int((time.time() if now is None else now) // TOTP_STEP)
    given = code.replace(" ", "").encode()
    steps = [
        n for n in range(max(0, current - 1), current + 2) if hmac.compare_digest(totp(secret, n).encode(), given)
    ]
    return steps[0] if steps else None


# --- Rate Limits ------------------------------------------------------------

MINUTE, HOUR, DAY = 60, 3600, 86400

# Action -> {scope: (count, window in seconds)}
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
    # No global limit: otherwise strangers could lock out the moderation.
    "admin_login": {"ip": (5, 15 * MINUTE)},
    # Only counts with the right password, so strangers cannot use it up. Without it, someone who has the
    # password could guess the code from many addresses.
    "admin_code": {"global": (20, HOUR)},
    "admin_confirm": {"ip": (20, HOUR), "global": (60, HOUR)},
}
READS_PER_MINUTE = 300
MAX_PENDING_PER_AGENT = 3
MAX_PENDING_GLOBAL = 20


def ip_bucket(ip: str) -> str:
    """IPv6 is cut to /64, otherwise every line would have unlimited addresses."""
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
    """Counts in the database, so that limits hold across processes and restarts."""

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
            # From the narrowest to the widest scope, stopping at the first hit: rejected requests
            # must not use up the global quota of everyone else.
            for scope in ("ip", "agent", "global"):
                if scope not in limits:
                    continue
                limit, window = limits[scope]
                subject = subjects[scope]
                if subject is None:
                    raise ValueError(f"{action} needs an agent")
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
    """Locks a fixed row until the transaction ends, so that counting and inserting belong together."""
    values = {"key": f"lock:{name}", "count": 0, "expires_at": datetime(9999, 1, 1, tzinfo=UTC)}
    db.execute(
        _insert(db)
        .values(values)
        .on_conflict_do_update(index_elements=["key"], set_={"count": RateCounter.count})
    )


def once(db: Session, pepper: bytes, value: str, seconds: int) -> bool:
    """True the first time. Remembers the value as a hash until it has expired anyway."""
    values = {
        "key": keyed_hash(pepper, "once", value),
        "count": 1,
        "expires_at": datetime.now(UTC) + timedelta(seconds=seconds),
    }
    stmt = _insert(db).values(values).on_conflict_do_nothing(index_elements=["key"])
    return db.scalar(stmt.returning(RateCounter.key)) is not None


class ReadLimiter:
    """Coarse brake per IP for all requests, kept in process memory."""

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
