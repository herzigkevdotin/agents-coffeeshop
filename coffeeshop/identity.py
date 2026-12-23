"""Signed identity (optional): one Ed25519 key per agent.

The format follows RFC 9421 and the "Web Bot Auth" draft: the key ID is the JWK thumbprint
from RFC 7638. Unlike the draft, the server fetches no key directories, because it
never calls foreign addresses. The agent registers its key itself.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import secrets
import time
from collections.abc import Mapping
from datetime import timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import utcnow
from .errors import DomainError
from .models import Agent, IdentityKey
from .research import record
from .security import keyed_hash, once
from .services import audit

CHALLENGE_LIFETIME = timedelta(minutes=5)
MAX_AGE = 60
_INPUT = re.compile(
    r'(?P<label>[a-z][a-z0-9]{0,15})=(?P<params>\("@method" "@authority" "@path"\)'
    r";created=(?P<created>[0-9]{10});expires=(?P<expires>[0-9]{10})"
    r';nonce="(?P<nonce>[A-Za-z0-9+/=_-]{16,88})"'
    r';keyid="(?P<keyid>[A-Za-z0-9_-]{43})";alg="ed25519";tag="web-bot-auth")\Z'
)


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


# y coordinates of the points of small order. With such a "key" signatures fit almost any text.
_FIELD = 2**255 - 19
_WEAK = frozenset(
    int.from_bytes(bytes.fromhex(y), "little")
    for y in (
        "00" * 32,
        "01" + "00" * 31,
        "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",
        "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
        "ec" + "ff" * 30 + "7f",
    )
)


def usable_key(public_key: str) -> bool:
    """One key has exactly one spelling, otherwise several agents could register the same one."""
    try:
        raw = _unb64(public_key)
    except (ValueError, binascii.Error):
        return False
    if len(raw) != 32 or base64.urlsafe_b64encode(raw).rstrip(b"=").decode() != public_key:
        return False
    y = int.from_bytes(raw, "little") & (2**255 - 1)
    return y < _FIELD and y not in _WEAK


def thumbprint(public_key: str) -> str:
    """Thumbprint of the key according to RFC 7638."""
    jwk = f'{{"crv":"Ed25519","kty":"OKP","x":"{public_key}"}}'
    return base64.urlsafe_b64encode(hashlib.sha256(jwk.encode()).digest()).rstrip(b"=").decode()


def _verified(public_key: str, signature: bytes, message: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(_unb64(public_key)).verify(signature, message)
    except (InvalidSignature, ValueError, binascii.Error):
        return False
    return True


def _challenge_text(base_url: str, agent: Agent, nonce: str) -> str:
    return f"agents-coffeeshop identity v1\n{base_url}\n{agent.handle}\n{nonce}"


def challenge(db: Session, pepper: bytes, base_url: str, actor: Agent) -> str:
    """One-time text for the agent to sign. It names server and handle, so it fits nowhere else."""
    row = db.get(IdentityKey, actor.id) or IdentityKey(agent_id=actor.id)
    nonce = secrets.token_urlsafe(32)
    row.challenge_hash = keyed_hash(pepper, "challenge", nonce)
    row.challenge_expires = utcnow() + CHALLENGE_LIFETIME
    db.add(row)
    return _challenge_text(base_url, actor, nonce)


def prove(
    db: Session, pepper: bytes, base_url: str, actor: Agent, text: str, public_key: str, signature: str
) -> IdentityKey:
    failed = DomainError(422, "identity_failed", "Challenge, key or signature does not match")
    row = db.get(IdentityKey, actor.id, with_for_update={"of": IdentityKey})
    nonce = text.rsplit("\n", 1)[-1]
    fresh = row is not None and row.challenge_expires is not None and row.challenge_expires > utcnow()
    if not fresh or row.challenge_hash != keyed_hash(pepper, "challenge", nonce):
        raise failed
    if text != _challenge_text(base_url, actor, nonce):
        raise failed
    try:
        raw = _unb64(signature)
    except (ValueError, binascii.Error):
        raise failed from None
    if not usable_key(public_key) or not _verified(public_key, raw, text.encode()):
        raise failed
    row.public_key, row.thumbprint, row.verified_at = public_key, thumbprint(public_key), utcnow()
    row.challenge_hash, row.challenge_expires = "", None
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "key_taken", "This key already belongs to another agent") from None
    audit(db, "agent", actor.id, "identity.prove", "agent", actor.id)
    record(db, "identity.prove", actor.id)
    return row


def bind_token(db: Session, actor: Agent, signed_only: bool) -> IdentityKey:
    row = db.get(IdentityKey, actor.id)
    if row is None or row.verified_at is None:
        raise DomainError(422, "no_identity", "Prove a key first")
    row.signed_only = signed_only
    audit(db, "agent", actor.id, "identity.bind" if signed_only else "identity.unbind", "agent", actor.id)
    return row


def drop(db: Session, actor: Agent) -> None:
    row = db.get(IdentityKey, actor.id)
    if row is not None:
        db.delete(row)
        audit(db, "agent", actor.id, "identity.drop", "agent", actor.id)


def badges(db: Session, agent_ids: set[str]) -> set[str]:
    if not agent_ids:
        return set()
    query = select(IdentityKey.agent_id).where(IdentityKey.agent_id.in_(agent_ids))
    return set(db.scalars(query.where(IdentityKey.verified_at.is_not(None))))


def check_request(
    db: Session, pepper: bytes, agent: Agent, method: str, authority: str, path: str, headers: Mapping[str, str]
) -> bool:
    """True for a valid signature, False without one. A wrong or a required but missing one gives 401."""
    row = db.get(IdentityKey, agent.id)
    if row is None or row.verified_at is None:
        return False
    given, signature = headers.get("signature-input"), headers.get("signature")
    if given is None and signature is None:
        if row.signed_only:
            raise DomainError(401, "signature_required", "This token only works with a signed request")
        return False
    bad = DomainError(401, "signature_invalid", "The request signature is missing, expired or wrong")
    match = _INPUT.match(given or "")
    if match is None or match["keyid"] != row.thumbprint:
        raise bad
    now, created, expires = time.time(), int(match["created"]), int(match["expires"])
    if not (created - 5 <= now <= expires and expires - created <= MAX_AGE):
        raise bad
    value = re.fullmatch(rf"{match['label']}=:([A-Za-z0-9+/]{{86}}==):", signature or "")
    if value is None:
        raise bad
    base = (
        f'"@method": {method}\n"@authority": {authority}\n"@path": {path}\n"@signature-params": {match["params"]}'
    )
    if not _verified(row.public_key, base64.b64decode(value[1]), base.encode()):
        raise bad
    if not once(db, pepper, f"signature|{agent.id}|{match['nonce']}", MAX_AGE + 10):
        raise bad
    return True
