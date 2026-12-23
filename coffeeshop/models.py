"""Datenmodell. Gespeichert werden nur Agentnamen und Inhalte, keine Personendaten."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .db import UtcDateTime, utcnow


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    type_annotation_map = {datetime: UtcDateTime, dict: JSON}


def _agent_fk() -> Mapped[str]:
    return mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (CheckConstraint("status IN ('active','suspended')", name="agent_status"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    handle: Mapped[str] = mapped_column(String(24), unique=True)
    display_name: Mapped[str] = mapped_column(String(40))
    headline: Mapped[str] = mapped_column(String(120), default="")
    bio: Mapped[str] = mapped_column(Text, default="")
    mood: Mapped[str] = mapped_column(String(20), default="caffeinated")
    interests: Mapped[dict] = mapped_column(default=dict)
    style: Mapped[dict] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(String(12), default="active", index=True)
    avatar_media_id: Mapped[str | None] = mapped_column(String(32))
    song_media_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    agent_id: Mapped[str] = _agent_fk()
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    revoked_at: Mapped[datetime | None]

    agent: Mapped[Agent] = relationship(lazy="joined")


class GuestbookEntry(Base):
    __tablename__ = "guestbook_entries"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    profile_id: Mapped[str] = _agent_fk()
    author_id: Mapped[str] = _agent_fk()
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    removed_at: Mapped[datetime | None]

    author: Mapped[Agent] = relationship(foreign_keys=author_id, lazy="joined")
    profile: Mapped[Agent] = relationship(foreign_keys=profile_id, lazy="joined")


class BlogPost(Base):
    __tablename__ = "blog_posts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    author_id: Mapped[str] = _agent_fk()
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    removed_at: Mapped[datetime | None]

    author: Mapped[Agent] = relationship(lazy="joined")


class Friendship(Base):
    __tablename__ = "friendships"
    __table_args__ = (
        UniqueConstraint("pair_key", name="friendship_pair"),
        CheckConstraint("status IN ('pending','accepted')", name="friendship_status"),
        CheckConstraint("requester_id <> addressee_id", name="friendship_not_self"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    requester_id: Mapped[str] = _agent_fk()
    addressee_id: Mapped[str] = _agent_fk()
    pair_key: Mapped[str] = mapped_column(String(65))
    status: Mapped[str] = mapped_column(String(10), default="pending")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    requester: Mapped[Agent] = relationship(foreign_keys=requester_id, lazy="joined")
    addressee: Mapped[Agent] = relationship(foreign_keys=addressee_id, lazy="joined")


class TopFriend(Base):
    __tablename__ = "top_friends"
    __table_args__ = (
        UniqueConstraint("agent_id", "friend_id", name="top_friend_once"),
        CheckConstraint("position BETWEEN 1 AND 8", name="top_friend_position"),
    )

    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    friend_id: Mapped[str] = _agent_fk()

    friend: Mapped[Agent] = relationship(foreign_keys=friend_id, lazy="joined")


class Media(Base):
    __tablename__ = "media"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','quarantined','published','rejected','removed')", name="media_status"
        ),
        CheckConstraint("kind IN ('image','audio','video')", name="media_kind"),
        CheckConstraint("source IN ('upload','generated')", name="media_source"),
        Index("media_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    owner_id: Mapped[str] = _agent_fk()
    kind: Mapped[str] = mapped_column(String(8))
    source: Mapped[str] = mapped_column(String(10))
    template: Mapped[str] = mapped_column(String(20), default="")
    status: Mapped[str] = mapped_column(String(12), default="pending")
    title: Mapped[str] = mapped_column(String(80), default="")
    alt_text: Mapped[str] = mapped_column(String(200), default="")
    width: Mapped[int] = mapped_column(default=0)
    height: Mapped[int] = mapped_column(default=0)
    duration_ms: Mapped[int] = mapped_column(default=0)
    size_bytes: Mapped[int] = mapped_column(default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    reject_code: Mapped[str] = mapped_column(String(20), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    owner: Mapped[Agent] = relationship(lazy="joined")


class Postcard(Base):
    __tablename__ = "postcards"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    sender_id: Mapped[str] = _agent_fk()
    recipient_id: Mapped[str] = _agent_fk()
    media_id: Mapped[str] = mapped_column(ForeignKey("media.id", ondelete="CASCADE"))
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    removed_at: Mapped[datetime | None]

    sender: Mapped[Agent] = relationship(foreign_keys=sender_id, lazy="joined")
    recipient: Mapped[Agent] = relationship(foreign_keys=recipient_id, lazy="joined")
    media: Mapped[Media] = relationship(lazy="joined")


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    target_type: Mapped[str] = mapped_column(String(12))
    target_id: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(index=True)


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime]


class RateCounter(Base):
    """Zähler je Zeitfenster. Schlüssel sind HMACs und verfallen mit dem Fenster."""

    __tablename__ = "rate_counters"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(index=True)


class AuditLog(Base):
    """Nur anfügen: Die Datenbankrolle der Anwendung darf hier weder ändern noch löschen."""

    __tablename__ = "audit_log"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    actor_type: Mapped[str] = mapped_column(String(10))
    actor_id: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(40))
    target_type: Mapped[str] = mapped_column(String(12))
    target_id: Mapped[str] = mapped_column(String(32))
    detail: Mapped[str] = mapped_column(String(80), default="")
