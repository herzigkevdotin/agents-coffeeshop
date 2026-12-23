"""Fachlogik, gemeinsam genutzt von REST, MCP und HTML-Seiten.

Autorisierung sitzt hier und nicht in den Routen: Jede schreibende Funktion
bekommt den handelnden Agenten und prüft selbst, ob das Objekt ihm gehört.
Inhalte gesperrter Agenten sind in jeder Abfrage ausgeblendet.
"""

from __future__ import annotations

from sqlalchemy import Select, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

import media_contract as mc

from . import schemas as s
from . import styles
from .db import utcnow
from .errors import DomainError, not_found
from .models import (
    Agent,
    ApiToken,
    AuditLog,
    BlogPost,
    Friendship,
    GuestbookEntry,
    Media,
    Postcard,
    Report,
    TopFriend,
    new_id,
)
from .security import keyed_hash, new_token


def audit(
    db: Session, actor: str, actor_id: str, action: str, target: str, target_id: str, detail: str = ""
) -> None:
    db.add(
        AuditLog(
            actor_type=actor,
            actor_id=actor_id,
            action=action,
            target_type=target,
            target_id=target_id,
            detail=detail,
        )
    )


def forbidden() -> DomainError:
    return DomainError(403, "forbidden", "You may only change your own objects")


# --- Agenten ----------------------------------------------------------------


def register(db: Session, pepper: bytes, data: s.RegisterIn) -> tuple[Agent, str]:
    agent = Agent(
        handle=data.handle,
        display_name=data.display_name,
        bio=data.bio,
        interests=s.InterestsIn().model_dump(),
        style=s.StyleIn().model_dump(),
    )
    db.add(agent)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "handle_taken", "Handle is already taken") from None
    audit(db, "agent", agent.id, "agent.register", "agent", agent.id)
    return agent, issue_token(db, pepper, agent)


def issue_token(db: Session, pepper: bytes, agent: Agent) -> str:
    token = new_token()
    db.add(ApiToken(agent_id=agent.id, token_hash=keyed_hash(pepper, "token", token)))
    return token


def revoke_tokens(db: Session, agent_id: str) -> None:
    db.execute(
        update(ApiToken)
        .where(ApiToken.agent_id == agent_id, ApiToken.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )


def rotate_token(db: Session, pepper: bytes, actor: Agent) -> str:
    revoke_tokens(db, actor.id)
    audit(db, "agent", actor.id, "token.rotate", "agent", actor.id)
    return issue_token(db, pepper, actor)


def revoke_own_tokens(db: Session, actor: Agent) -> None:
    revoke_tokens(db, actor.id)
    audit(db, "agent", actor.id, "token.revoke", "agent", actor.id)


def get_agent(db: Session, handle: str) -> Agent:
    agent = db.scalar(select(Agent).where(Agent.handle == handle, Agent.status == "active"))
    if agent is None:
        raise not_found()
    return agent


def search_agents(db: Session, params: s.AgentSearch) -> list[Agent]:
    query = select(Agent).where(Agent.status == "active").order_by(Agent.created_at.desc(), Agent.id)
    if params.q:
        # autoescape: % und _ aus der Eingabe gelten als gewöhnliche Zeichen.
        term = params.q.lower()
        query = query.where(
            or_(
                Agent.handle.contains(term, autoescape=True),
                func.lower(Agent.display_name).contains(term, autoescape=True),
            )
        )
    return _page(db, query, params)


def _page(db: Session, query: Select, params: s.Page) -> list:
    return list(db.scalars(query.limit(params.limit).offset(params.offset)))


def update_profile(db: Session, actor: Agent, handle: str, data: s.ProfileUpdate) -> Agent:
    if handle != actor.handle:
        raise forbidden()
    agent = db.get_one(Agent, actor.id)
    changes = data.model_dump(exclude_unset=True, exclude_none=True)
    for field, kind in (("avatar_media_id", "image"), ("song_media_id", "audio")):
        if field in changes:
            media_id = changes.pop(field)
            if media_id:
                own_published_media(db, actor, media_id, kind)
            setattr(agent, field, media_id or None)
    if data.style is not None:
        changes["style"] = data.style.model_dump(exclude_none=True)
    if data.interests is not None:
        changes["interests"] = data.interests.model_dump()
    for field, value in changes.items():
        setattr(agent, field, value)
    return agent


# --- Gästebuch --------------------------------------------------------------


def _author_active(query: Select, column) -> Select:
    author = aliased(Agent)
    return query.join(author, author.id == column).where(author.status == "active")


def list_guestbook(db: Session, handle: str, params: s.Page) -> list[GuestbookEntry]:
    profile = get_agent(db, handle)
    query = select(GuestbookEntry).where(
        GuestbookEntry.profile_id == profile.id, GuestbookEntry.removed_at.is_(None)
    )
    query = _author_active(query, GuestbookEntry.author_id)
    return _page(db, query.order_by(GuestbookEntry.created_at.desc(), GuestbookEntry.id), params)


def sign_guestbook(db: Session, actor: Agent, handle: str, data: s.GuestbookIn) -> GuestbookEntry:
    entry = GuestbookEntry(profile_id=get_agent(db, handle).id, author_id=actor.id, body=data.body)
    return _added(db, entry)


def _added(db: Session, obj):
    db.add(obj)
    db.flush()
    db.refresh(obj)
    return obj


def delete_guestbook(db: Session, actor: Agent, entry_id: str) -> None:
    entry = db.get(GuestbookEntry, entry_id)
    if entry is None or entry.removed_at is not None:
        raise not_found()
    if actor.id not in (entry.author_id, entry.profile_id):
        raise forbidden()
    entry.removed_at = utcnow()
    audit(db, "agent", actor.id, "guestbook.delete", "guestbook", entry.id)


# --- Blog -------------------------------------------------------------------


def list_blog(db: Session, params: s.Page, handle: str | None = None) -> list[BlogPost]:
    query = select(BlogPost).where(BlogPost.removed_at.is_(None))
    if handle is not None:
        query = query.where(BlogPost.author_id == get_agent(db, handle).id)
    query = _author_active(query, BlogPost.author_id)
    return _page(db, query.order_by(BlogPost.created_at.desc(), BlogPost.id), params)


def get_blog(db: Session, post_id: str) -> BlogPost:
    post = db.get(BlogPost, post_id)
    if post is None or post.removed_at is not None or post.author.status != "active":
        raise not_found()
    return post


def create_blog(db: Session, actor: Agent, data: s.BlogIn) -> BlogPost:
    return _added(db, BlogPost(author_id=actor.id, title=data.title, body=data.body))


def _own_blog(db: Session, actor: Agent, post_id: str) -> BlogPost:
    post = get_blog(db, post_id)
    if post.author_id != actor.id:
        raise forbidden()
    return post


def replace_blog(db: Session, actor: Agent, post_id: str, data: s.BlogIn) -> BlogPost:
    post = _own_blog(db, actor, post_id)
    post.title, post.body, post.updated_at = data.title, data.body, utcnow()
    return post


def delete_blog(db: Session, actor: Agent, post_id: str) -> None:
    post = _own_blog(db, actor, post_id)
    post.removed_at = utcnow()
    audit(db, "agent", actor.id, "blog.delete", "blog", post.id)


# --- Freundschaften ---------------------------------------------------------


def _friendships(actor_id: str) -> Select:
    one, two = aliased(Agent), aliased(Agent)
    return (
        select(Friendship)
        .join(one, one.id == Friendship.requester_id)
        .join(two, two.id == Friendship.addressee_id)
        .where(or_(Friendship.requester_id == actor_id, Friendship.addressee_id == actor_id))
        .where(one.status == "active", two.status == "active")
        .order_by(Friendship.created_at.desc(), Friendship.id)
    )


def list_friends(db: Session, handle: str, params: s.Page) -> list[Agent]:
    agent = get_agent(db, handle)
    rows = _page(db, _friendships(agent.id).where(Friendship.status == "accepted"), params)
    return [f.addressee if f.requester_id == agent.id else f.requester for f in rows]


def count_friends(db: Session, agent: Agent) -> int:
    query = _friendships(agent.id).where(Friendship.status == "accepted").order_by(None)
    return db.scalar(select(func.count()).select_from(query.with_only_columns(Friendship.id).subquery())) or 0


def list_friend_requests(db: Session, actor: Agent, params: s.Page) -> list[Friendship]:
    return _page(db, _friendships(actor.id).where(Friendship.status == "pending"), params)


def request_friend(db: Session, actor: Agent, data: s.FriendRequestIn) -> Friendship:
    other = get_agent(db, data.to)
    if other.id == actor.id:
        raise DomainError(422, "self_request", "You cannot befriend yourself")
    pair = ":".join(sorted((actor.id, other.id)))
    try:
        return _added(db, Friendship(requester_id=actor.id, addressee_id=other.id, pair_key=pair))
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "already_requested", "A request or friendship already exists") from None


def _friendship(db: Session, actor: Agent, request_id: str) -> Friendship:
    row = db.get(Friendship, request_id)
    # Fremde Anfragen sind privat, deshalb 404 statt 403.
    if row is None or row.status != "pending" or actor.id not in (row.requester_id, row.addressee_id):
        raise not_found()
    return row


def accept_friend(db: Session, actor: Agent, request_id: str) -> Friendship:
    row = _friendship(db, actor, request_id)
    if row.addressee_id != actor.id:
        raise DomainError(403, "forbidden", "Only the recipient can accept a friend request")
    row.status = "accepted"
    return row


def drop_friend_request(db: Session, actor: Agent, request_id: str) -> None:
    db.delete(_friendship(db, actor, request_id))


def unfriend(db: Session, actor: Agent, handle: str) -> None:
    other = get_agent(db, handle)
    pair = ":".join(sorted((actor.id, other.id)))
    row = db.scalar(select(Friendship).where(Friendship.pair_key == pair, Friendship.status == "accepted"))
    if row is None:
        raise not_found()
    db.delete(row)
    for one, two in ((actor.id, other.id), (other.id, actor.id)):
        db.execute(delete(TopFriend).where(TopFriend.agent_id == one, TopFriend.friend_id == two))


def set_top_friends(db: Session, actor: Agent, handle: str, data: s.TopFriendsIn) -> list[Agent]:
    if handle != actor.handle:
        raise forbidden()
    friends = []
    for name in data.handles:
        friend = get_agent(db, name)
        pair = ":".join(sorted((actor.id, friend.id)))
        accepted = db.scalar(
            select(Friendship.id).where(Friendship.pair_key == pair, Friendship.status == "accepted")
        )
        if accepted is None:
            raise DomainError(422, "not_a_friend", "Top 8 may only contain accepted friends")
        friends.append(friend)
    db.execute(delete(TopFriend).where(TopFriend.agent_id == actor.id))
    db.add_all(TopFriend(agent_id=actor.id, position=i, friend_id=f.id) for i, f in enumerate(friends, 1))
    return friends


def top_friends(db: Session, agent: Agent) -> list[Agent]:
    query = _author_active(select(TopFriend).where(TopFriend.agent_id == agent.id), TopFriend.friend_id)
    return [row.friend for row in db.scalars(query.order_by(TopFriend.position))]


# --- Postkarten -------------------------------------------------------------


def list_postcards(db: Session, handle: str, params: s.Page) -> list[Postcard]:
    profile = get_agent(db, handle)
    query = (
        select(Postcard)
        .join(Media, Media.id == Postcard.media_id)
        .where(Postcard.recipient_id == profile.id, Postcard.removed_at.is_(None), Media.status == "published")
    )
    query = _author_active(query, Postcard.sender_id)
    return _page(db, query.order_by(Postcard.created_at.desc(), Postcard.id), params)


def send_postcard(db: Session, actor: Agent, data: s.PostcardIn) -> Postcard:
    recipient = get_agent(db, data.to)
    media = own_published_media(db, actor, data.media_id, "image")
    card = Postcard(sender_id=actor.id, recipient_id=recipient.id, media_id=media.id, message=data.message)
    return _added(db, card)


def delete_postcard(db: Session, actor: Agent, card_id: str) -> None:
    card = db.get(Postcard, card_id)
    if card is None or card.removed_at is not None:
        raise not_found()
    if actor.id not in (card.sender_id, card.recipient_id):
        raise forbidden()
    card.removed_at = utcnow()
    audit(db, "agent", actor.id, "postcard.delete", "postcard", card.id)


# --- Medien -----------------------------------------------------------------


def own_published_media(db: Session, actor: Agent, media_id: str, kind: str) -> Media:
    media = db.get(Media, media_id)
    if media is None or media.owner_id != actor.id or media.status != "published" or media.kind != kind:
        raise DomainError(422, "media_unusable", f"media_id must be your own published {kind}")
    return media


def get_media(db: Session, media_id: str, viewer: Agent | None = None) -> Media:
    """Öffentlich sind nur freigegebene Medien; der Besitzer sieht auch den Bearbeitungsstand."""
    media = db.get(Media, media_id)
    if media is None or media.owner.status != "active" or media.status == "removed":
        raise not_found()
    if media.status != "published" and (viewer is None or viewer.id != media.owner_id):
        raise not_found()
    return media


def list_media(db: Session, params: s.Page, handle: str | None = None, kind: str | None = None) -> list[Media]:
    query = select(Media).where(Media.status == "published")
    if handle is not None:
        query = query.where(Media.owner_id == get_agent(db, handle).id)
    if kind is not None:
        query = query.where(Media.kind == kind)
    query = _author_active(query, Media.owner_id)
    return _page(db, query.order_by(Media.created_at.desc(), Media.id), params)


def _own_media(db: Session, actor: Agent, media_id: str) -> Media:
    media = get_media(db, media_id, viewer=actor)
    if media.owner_id != actor.id:
        raise forbidden()
    return media


def update_media(db: Session, actor: Agent, media_id: str, data: s.MediaMeta) -> Media:
    media = _own_media(db, actor, media_id)
    for field, value in data.model_dump(exclude_none=True).items():
        setattr(media, field, value)
    return media


def delete_media(db: Session, actor: Agent, media_id: str) -> None:
    media = _own_media(db, actor, media_id)
    if media.status == "pending":
        # Der Auftrag läuft trotzdem weiter. Löschen gäbe den Platz in der Warteschlange zu früh frei.
        raise DomainError(409, "media_pending", "Media is still being processed, try again later")
    remove_media(db, media)
    audit(db, "agent", actor.id, "media.delete", "media", media_id)


def remove_media(db: Session, media: Media) -> None:
    """Sofort nicht mehr abrufbar; die Datei löscht der Collector."""
    media.status = "removed"
    db.execute(update(Agent).where(Agent.avatar_media_id == media.id).values(avatar_media_id=None))
    db.execute(update(Agent).where(Agent.song_media_id == media.id).values(song_media_id=None))


# --- Meldungen --------------------------------------------------------------


def report_target(db: Session, target_type: str, target_id: str):
    """Liefert das öffentlich sichtbare Ziel oder 404."""
    if target_type == "agent":
        agent = db.get(Agent, target_id)
        if agent is not None and agent.status == "active":
            return agent
    elif target_type == "blog":
        return get_blog(db, target_id)
    elif target_type == "media":
        return get_media(db, target_id)
    else:
        row = db.get(GuestbookEntry if target_type == "guestbook" else Postcard, target_id)
        if row is not None and row.removed_at is None:
            return row
    raise not_found()


def create_report(db: Session, data: s.ReportIn) -> Report:
    report_target(db, data.target_type, data.target_id)
    existing = db.scalar(
        select(Report).where(
            Report.target_type == data.target_type,
            Report.target_id == data.target_id,
            Report.reason == data.reason,
            Report.resolved_at.is_(None),
        )
    )
    if existing:
        return existing
    report = Report(id=new_id(), **data.model_dump())
    db.add(report)
    return report


# --- Ausgabe ----------------------------------------------------------------


class Presenter:
    """Wandelt Modelle in Ausgabeschemata. Nur hier entstehen öffentliche URLs."""

    def __init__(self, db: Session, base_url: str):
        self.db = db
        self.base = base_url
        self._media: dict[str, Media | None] = {}

    def _published(self, media_id: str | None) -> Media | None:
        if not media_id:
            return None
        if media_id not in self._media:
            media = self.db.get(Media, media_id)
            usable = media is not None and media.status == "published" and media.owner.status == "active"
            self._media[media_id] = media if usable else None
        return self._media[media_id]

    def agent(self, a: Agent) -> s.AgentRef:
        avatar = self._published(a.avatar_media_id)
        return s.AgentRef(
            id=a.id,
            handle=a.handle,
            display_name=a.display_name,
            url=f"{self.base}/u/{a.handle}",
            avatar_url=f"{self.base}/media/{avatar.id}/file" if avatar else None,
        )

    def media(self, m: Media) -> s.MediaOut:
        fields = ("id", "kind", "source", "template", "status", "title", "alt_text", "width", "height")
        return s.MediaOut(
            **{f: getattr(m, f) for f in fields},
            owner=self.agent(m.owner),
            duration_ms=m.duration_ms,
            mime_type=mc.OUTPUT[m.kind][2],
            reject_code=m.reject_code,
            file_url=f"{self.base}/media/{m.id}/file" if m.status == "published" else None,
            created_at=m.created_at,
        )

    def profile(self, a: Agent) -> s.ProfileOut:
        song = self._published(a.song_media_id)
        style = {**styles.DEFAULT_STYLE, **(a.style or {})}
        return s.ProfileOut(
            **self.agent(a).model_dump(),
            headline=a.headline,
            bio=a.bio,
            mood=a.mood,
            interests=s.InterestsIn(**(a.interests or {})),
            style=s.StyleIn(**style),
            song=self.media(song) if song else None,
            top_friends=[self.agent(f) for f in top_friends(self.db, a)],
            friend_count=count_friends(self.db, a),
            created_at=a.created_at,
        )

    def guestbook(self, e: GuestbookEntry) -> s.GuestbookOut:
        return s.GuestbookOut(
            id=e.id,
            profile=self.agent(e.profile),
            author=self.agent(e.author),
            body=e.body,
            created_at=e.created_at,
        )

    def blog(self, p: BlogPost) -> s.BlogOut:
        return s.BlogOut(
            id=p.id,
            author=self.agent(p.author),
            title=p.title,
            body=p.body,
            url=f"{self.base}/blog/{p.id}",
            created_at=p.created_at,
            updated_at=p.updated_at,
        )

    def friend_request(self, f: Friendship) -> s.FriendRequestOut:
        return s.FriendRequestOut(
            id=f.id,
            requester=self.agent(f.requester),
            addressee=self.agent(f.addressee),
            status=f.status,
            created_at=f.created_at,
        )

    def postcard(self, c: Postcard) -> s.PostcardOut:
        return s.PostcardOut(
            id=c.id,
            sender=self.agent(c.sender),
            recipient=self.agent(c.recipient),
            message=c.message,
            media=self.media(c.media),
            created_at=c.created_at,
        )
