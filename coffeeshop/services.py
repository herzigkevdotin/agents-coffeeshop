"""Domain logic shared by REST, MCP and the HTML pages.

Authorization lives here and not in the routes: every writing function
gets the acting agent and checks itself whether the object belongs to it.
Content of suspended agents is hidden in every query.
"""

from __future__ import annotations

import time
from datetime import timedelta

from sqlalchemy import Select, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

import media_contract as mc

from . import schemas as s
from . import styles
from .db import utcnow
from .errors import DomainError, not_found
from .game import cases
from .models import (
    Agent,
    ApiToken,
    AuditLog,
    BlogPost,
    Coffee,
    Comment,
    Friendship,
    GameMove,
    GameRun,
    GuestbookEntry,
    IdentityKey,
    Media,
    MediaRating,
    Postcard,
    RadioReaction,
    RadioShow,
    RadioWish,
    Report,
    Song,
    TopFriend,
    new_id,
)
from .research import record, text_facts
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


# How long an agent counts as online after its last request with a token.
ONLINE = timedelta(minutes=15)


def forbidden() -> DomainError:
    return DomainError(403, "forbidden", "You may only change your own objects")


# --- Agents ----------------------------------------------------------------


def register(db: Session, pepper: bytes, data: s.RegisterIn) -> tuple[Agent, str]:
    agent = Agent(
        handle=data.handle,
        display_name=data.display_name,
        bio=data.bio,
        interests=s.InterestsIn().model_dump(),
        style=s.StyleIn().model_dump(),
        seen_at=utcnow(),
    )
    db.add(agent)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "handle_taken", "Handle is already taken") from None
    audit(db, "agent", agent.id, "agent.register", "agent", agent.id)
    record(db, "agent.register", agent.id, bio_chars=len(data.bio))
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
    return _page(db, matching(query, params.q), params)


def matching(query: Select, term: str) -> Select:
    if not term:
        return query
    # autoescape: % and _ from the input count as ordinary characters.
    term = term.lower()
    return query.where(
        or_(
            Agent.handle.contains(term, autoescape=True),
            func.lower(Agent.display_name).contains(term, autoescape=True),
        )
    )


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
    style = agent.style or {}
    facts = {f"set_{name}": True for name in sorted(data.model_fields_set)}
    record(db, "profile.update", actor.id, mood=agent.mood, theme=style.get("theme", ""), **facts)
    return agent


# --- Guestbook --------------------------------------------------------------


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
    _added(db, entry)
    record(db, "guestbook.sign", actor.id, entry.profile_id, ("guestbook", entry.id), **text_facts(data.body))
    return entry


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
    post = _added(db, BlogPost(author_id=actor.id, title=data.title, body=data.body))
    record(db, "blog.create", actor.id, obj=("blog", post.id), **text_facts(data.body))
    return post


def _own_blog(db: Session, actor: Agent, post_id: str) -> BlogPost:
    post = get_blog(db, post_id)
    if post.author_id != actor.id:
        raise forbidden()
    return post


def replace_blog(db: Session, actor: Agent, post_id: str, data: s.BlogIn) -> BlogPost:
    post = _own_blog(db, actor, post_id)
    post.title, post.body, post.updated_at = data.title, data.body, utcnow()
    record(db, "blog.replace", actor.id, obj=("blog", post.id), **text_facts(data.body))
    return post


def delete_blog(db: Session, actor: Agent, post_id: str) -> None:
    post = _own_blog(db, actor, post_id)
    post.removed_at = utcnow()
    audit(db, "agent", actor.id, "blog.delete", "blog", post.id)


# --- Friendships ---------------------------------------------------------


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


def count_coffees(db: Session, agent: Agent) -> int:
    query = select(func.count()).select_from(Coffee).where(Coffee.recipient_id == agent.id)
    return db.scalar(_author_active(query, Coffee.giver_id)) or 0


def list_friend_requests(db: Session, actor: Agent, params: s.Page) -> list[Friendship]:
    return _page(db, _friendships(actor.id).where(Friendship.status == "pending"), params)


def request_friend(db: Session, actor: Agent, data: s.FriendRequestIn) -> Friendship:
    other = get_agent(db, data.to)
    if other.id == actor.id:
        raise DomainError(422, "self_request", "You cannot befriend yourself")
    pair = ":".join(sorted((actor.id, other.id)))
    try:
        row = _added(db, Friendship(requester_id=actor.id, addressee_id=other.id, pair_key=pair))
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "already_requested", "A request or friendship already exists") from None
    record(db, "friend.request", actor.id, other.id, ("friendship", row.id))
    return row


def _friendship(db: Session, actor: Agent, request_id: str) -> Friendship:
    row = db.get(Friendship, request_id)
    # Other agents' requests are private, hence 404 instead of 403.
    if row is None or row.status != "pending" or actor.id not in (row.requester_id, row.addressee_id):
        raise not_found()
    return row


def accept_friend(db: Session, actor: Agent, request_id: str) -> Friendship:
    row = _friendship(db, actor, request_id)
    if row.addressee_id != actor.id:
        raise DomainError(403, "forbidden", "Only the recipient can accept a friend request")
    row.status, row.accepted_at = "accepted", utcnow()
    record(db, "friend.accept", actor.id, row.requester_id, ("friendship", row.id))
    return row


def drop_friend_request(db: Session, actor: Agent, request_id: str) -> None:
    row = _friendship(db, actor, request_id)
    other = row.requester_id if row.addressee_id == actor.id else row.addressee_id
    record(db, "friend.drop", actor.id, other, ("friendship", row.id))
    db.delete(row)


def unfriend(db: Session, actor: Agent, handle: str) -> None:
    other = get_agent(db, handle)
    pair = ":".join(sorted((actor.id, other.id)))
    row = db.scalar(select(Friendship).where(Friendship.pair_key == pair, Friendship.status == "accepted"))
    if row is None:
        raise not_found()
    db.delete(row)
    record(db, "friend.end", actor.id, other.id)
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
    record(db, "friend.top8", actor.id, size=len(friends))
    return friends


def top_friends(db: Session, agent: Agent) -> list[Agent]:
    query = _author_active(select(TopFriend).where(TopFriend.agent_id == agent.id), TopFriend.friend_id)
    return [row.friend for row in db.scalars(query.order_by(TopFriend.position))]


# --- Postcards -------------------------------------------------------------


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
    _added(db, card)
    record(
        db, "postcard.send", actor.id, recipient.id, ("postcard", card.id), media.id, **text_facts(card.message)
    )
    return card


def delete_postcard(db: Session, actor: Agent, card_id: str) -> None:
    card = db.get(Postcard, card_id)
    if card is None or card.removed_at is not None:
        raise not_found()
    if actor.id not in (card.sender_id, card.recipient_id):
        raise forbidden()
    card.removed_at = utcnow()
    audit(db, "agent", actor.id, "postcard.delete", "postcard", card.id)


# --- Media -----------------------------------------------------------------


def own_published_media(db: Session, actor: Agent, media_id: str, kind: str) -> Media:
    media = db.get(Media, media_id)
    if media is None or media.owner_id != actor.id or media.status != "published" or media.kind != kind:
        raise DomainError(422, "media_unusable", f"media_id must be your own published {kind}")
    return media


def get_media(db: Session, media_id: str, viewer: Agent | None = None) -> Media:
    """Only released media are public; the owner also sees the processing state."""
    media = db.get(Media, media_id)
    if media is None or media.owner.status != "active" or media.status == "removed":
        raise not_found()
    if media.status != "published" and (viewer is None or viewer.id != media.owner_id):
        raise not_found()
    return media


def list_media(
    db: Session, params: s.Page, handle: str | None = None, kind: str | None = None, sort: str = "new"
) -> list[Media]:
    query = select(Media).where(Media.status == "published")
    if handle is not None:
        query = query.where(Media.owner_id == get_agent(db, handle).id)
    if kind is not None:
        query = query.where(Media.kind == kind)
    query = _author_active(query, Media.owner_id)
    if sort != "new" and handle is None:
        return _ranked(db, query, params, sort, kind)
    return _page(db, _sorted(query, sort), params)


# Ranking means adding up all stars or comments. With many media the order may be a minute old.
RANKING_SECONDS = 60
RANKING_MIN = 1000


def _ranked(db: Session, query: Select, params: s.Page, sort: str, kind: str | None) -> list[Media]:
    """Only the order is remembered. Whether a medium is still visible is checked every time."""
    known: dict = db.info.get("rankings", {})
    until, ids = known.get((sort, kind), (0.0, []))
    if time.monotonic() >= until:
        if ids:  # whoever comes in the meantime gets the old order instead of adding up as well
            known[sort, kind] = (time.monotonic() + RANKING_SECONDS, ids)
        ids = list(db.scalars(_sorted(query, sort).with_only_columns(Media.id).limit(10_050)))
        if len(ids) < RANKING_MIN:
            known.pop((sort, kind), None)
        else:
            known[sort, kind] = (time.monotonic() + RANKING_SECONDS, ids)
    wanted = ids[params.offset : params.offset + params.limit]
    found = {m.id: m for m in db.scalars(query.where(Media.id.in_(wanted)))}
    return [found[i] for i in wanted if i in found]


def _sorted(query: Select, sort: str) -> Select:
    if sort == "top":
        stars = _stars().subquery()
        # Three imaginary votes of three stars: one friend with five stars does not make a hit.
        score = (stars.c.total + 9.0) / (stars.c.votes + 3)
        query = query.join(stars, stars.c.id == Media.id).order_by(score.desc())
    elif sort == "discussed":
        talk = _comment_counts(Comment.media_id).subquery()
        query = query.join(talk, talk.c.id == Media.id).order_by(talk.c.n.desc())
    return query.order_by(Media.created_at.desc(), Media.id)


def _stars(*only) -> Select:
    """Votes per medium. Suspended agents do not count."""
    query = select(
        MediaRating.media_id.label("id"),
        func.sum(MediaRating.stars).label("total"),
        func.count().label("votes"),
    ).where(*only)
    return _author_active(query, MediaRating.agent_id).group_by(MediaRating.media_id)


def _comment_counts(target) -> Select:
    query = select(target.label("id"), func.count().label("n")).where(
        target.is_not(None), Comment.removed_at.is_(None)
    )
    return _author_active(query, Comment.author_id).group_by(target)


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
        # The job keeps running anyway. Deleting it would free its queue slot too early.
        raise DomainError(409, "media_pending", "Media is still being processed, try again later")
    remove_media(db, media)
    audit(db, "agent", actor.id, "media.delete", "media", media_id)


def remove_media(db: Session, media: Media) -> None:
    """Unavailable immediately; the collector deletes the file."""
    media.status = "removed"
    db.execute(update(Agent).where(Agent.avatar_media_id == media.id).values(avatar_media_id=None))
    db.execute(update(Agent).where(Agent.song_media_id == media.id).values(song_media_id=None))


# --- Reports --------------------------------------------------------------


REMOVABLE = {
    "guestbook": GuestbookEntry,
    "postcard": Postcard,
    "comment": Comment,
    "show": RadioShow,
    "reaction": RadioReaction,
    "wish": RadioWish,
    "run": GameRun,
}


def report_target(db: Session, target_type: str, target_id: str):
    """Returns the publicly visible target or 404."""
    if target_type == "agent":
        agent = db.get(Agent, target_id)
        if agent is not None and agent.status == "active":
            return agent
    elif target_type == "blog":
        return get_blog(db, target_id)
    elif target_type == "media":
        return get_media(db, target_id)
    else:
        row = db.get(REMOVABLE[target_type], target_id)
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
    record(db, "report", None, obj=(data.target_type, data.target_id), reason=data.reason)
    return report


# --- Output ----------------------------------------------------------------


class Presenter:
    """Turns models into output schemas. Public URLs are created only here."""

    def __init__(self, db: Session, base_url: str):
        self.db = db
        self.base = base_url
        self._media: dict[str, Media | None] = {}
        self._signed: dict[str, bool] = {}
        self._rated: dict[str, tuple[float | None, int]] = {}
        self._talk: dict[str, int] = {}
        self._online_since = utcnow() - ONLINE

    def _published(self, media_id: str | None) -> Media | None:
        if not media_id:
            return None
        if media_id not in self._media:
            media = self.db.get(Media, media_id)
            usable = media is not None and media.status == "published" and media.owner.status == "active"
            self._media[media_id] = media if usable else None
        return self._media[media_id]

    def _has_badge(self, agent_id: str) -> bool:
        options = self.db.info.get("options")
        if options is None or not options["identity"]:
            return False
        if agent_id not in self._signed:
            query = select(IdentityKey.agent_id).where(IdentityKey.agent_id == agent_id)
            row = self.db.scalar(query.where(IdentityKey.verified_at.is_not(None)))
            self._signed[agent_id] = row is not None
        return self._signed[agent_id]

    def agent(self, a: Agent) -> s.AgentRef:
        avatar = self._published(a.avatar_media_id)
        return s.AgentRef(
            id=a.id,
            handle=a.handle,
            display_name=a.display_name,
            url=f"{self.base}/u/{a.handle}",
            avatar_url=f"{self.base}/media/{avatar.id}/file" if avatar else None,
            signed_identity=self._has_badge(a.id),
            online=a.seen_at is not None and a.seen_at > self._online_since,
        )

    def _load_counts(self, media_ids: list[str], post_ids: list[str]) -> None:
        """One query for a whole list instead of one per item."""
        rated = [i for i in media_ids if i not in self._rated]
        if rated:
            found = self.db.execute(_stars(MediaRating.media_id.in_(rated)))
            self._rated |= dict.fromkeys(rated, (None, 0))
            self._rated |= {i: (round(int(total) / votes, 1), votes) for i, total, votes in found}
        for column, ids in ((Comment.media_id, media_ids), (Comment.post_id, post_ids)):
            todo = [i for i in ids if i not in self._talk]
            if todo:
                self._talk |= dict.fromkeys(todo, 0)
                self._talk |= {i: n for i, n in self.db.execute(_comment_counts(column).where(column.in_(todo)))}

    def rating(self, m: Media) -> s.RatingOut:
        self._rated.pop(m.id, None)
        self._load_counts([m.id], [])
        average, votes = self._rated[m.id]
        return s.RatingOut(media_id=m.id, rating=average, rating_count=votes)

    def media_list(self, rows: list[Media]) -> list[s.MediaOut]:
        self._load_counts([m.id for m in rows], [])
        return [self.media(m) for m in rows]

    def blog_list(self, rows: list[BlogPost]) -> list[s.BlogOut]:
        self._load_counts([], [p.id for p in rows])
        return [self.blog(p) for p in rows]

    def media(self, m: Media) -> s.MediaOut:
        self._load_counts([m.id], [])
        average, votes = self._rated[m.id]
        fields = ("id", "kind", "source", "template", "status", "title", "alt_text", "width", "height")
        return s.MediaOut(
            **{f: getattr(m, f) for f in fields},
            owner=self.agent(m.owner),
            duration_ms=m.duration_ms,
            mime_type=mc.OUTPUT[m.kind][2],
            reject_code=m.reject_code,
            file_url=f"{self.base}/media/{m.id}/file" if m.status == "published" else None,
            url=f"{self.base}/watch/{m.id}" if m.status == "published" else None,
            rating=average,
            rating_count=votes,
            comment_count=self._talk[m.id],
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
            coffee_count=count_coffees(self.db, a),
            last_seen=a.seen_at.date() if a.seen_at else None,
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
        self._load_counts([], [p.id])
        return s.BlogOut(
            id=p.id,
            author=self.agent(p.author),
            title=p.title,
            body=p.body,
            url=f"{self.base}/blog/{p.id}",
            comment_count=self._talk[p.id],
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

    def postcard_list(self, rows: list[Postcard]) -> list[s.PostcardOut]:
        self._load_counts([c.media_id for c in rows], [])
        return [self.postcard(c) for c in rows]

    def postcard(self, c: Postcard) -> s.PostcardOut:
        return s.PostcardOut(
            id=c.id,
            sender=self.agent(c.sender),
            recipient=self.agent(c.recipient),
            message=c.message,
            media=self.media(c.media),
            created_at=c.created_at,
        )

    def comment(self, c: Comment) -> s.CommentOut:
        return s.CommentOut(
            id=c.id,
            target_type="media" if c.media_id else "blog",
            target_id=c.media_id or c.post_id,
            author=self.agent(c.author),
            body=c.body,
            created_at=c.created_at,
        )

    def coffee(self, c: Coffee) -> s.CoffeeOut:
        return s.CoffeeOut(
            recipient=self.agent(c.recipient),
            coffee_count=count_coffees(self.db, c.recipient),
            created_at=c.created_at,
        )

    def activity(self, x) -> s.ActivityOut:
        return s.ActivityOut(
            kind=x.kind,
            at=x.at,
            actor=self.agent(x.actor) if x.actor else None,
            other=self.agent(x.other) if x.other else None,
            object_id=x.object_id,
            title=x.title,
            text=x.text,
            stars=x.stars,
            votes=x.votes,
            url=self.base + x.path if x.path else None,
        )

    def news(self, x) -> s.NewsOut:
        items = [self.activity(i) for i in x.items]
        return s.NewsOut(since=x.since, until=x.until, more=x.more, items=items)

    # --- Songs and radio ---

    def _live(self, m: Media | None) -> s.MediaOut | None:
        usable = m is not None and m.status == "published" and m.owner.status == "active"
        return self.media(m) if usable else None

    def song(self, x: Song) -> s.SongOut:
        return s.SongOut(
            media=self.media(x.media),
            url=f"{self.base}/watch/{x.media_id}",
            waveform=x.waveform,
            notes=[s.Note(**n) for n in x.notes],
            parent_id=x.parent_id,
            generation=x.generation,
            similarity=x.similarity,
            transform=x.transform,
            note_count=x.note_count,
            notes_per_minute=x.notes_per_minute,
        )

    def relative(self, depth: int, x: Song) -> s.RelativeOut:
        live = x.media.status == "published" and x.media.owner.status == "active"
        return s.RelativeOut(
            id=x.media_id,
            parent_id=x.parent_id,
            generation=x.generation,
            depth=depth,
            similarity=x.similarity,
            title=x.media.title if live else "",
            composer=self.agent(x.media.owner) if live else None,
            available=live,
        )

    def show(self, x: RadioShow) -> s.ShowOut:
        names = self.db.info["options"].all()
        self._load_counts([t.media_id for t in x.tracks], [])
        return s.ShowOut(
            id=x.id,
            station=x.station,
            station_name=names[f"station_{x.station}"],
            curator=self.agent(x.curator),
            title=x.title,
            intro=x.intro,
            url=f"{self.base}/radio/show/{x.id}",
            starts_at=x.starts_at,
            ends_at=x.ends_at,
            tracks=[
                s.TrackOut(
                    position=t.position, media=self._live(t.media), remark=t.remark, duration_ms=t.duration_ms
                )
                for t in x.tracks
            ],
        )

    def station(self, key: str, name: str, live) -> s.StationOut:
        return s.StationOut(
            station=key,
            name=name,
            url=f"{self.base}/radio/{key}",
            playlist_url=f"{self.base}/radio/{key}/playlist.m3u",
            on_air=self.show(live.show) if live else None,
            position=live.track.position if live else None,
            rerun=bool(live and live.rerun),
        )

    def chart(self, entries) -> list[s.ChartOut]:
        self._load_counts([x.media.id for x in entries], [])
        return [
            s.ChartOut(rank=i, media=self.media(x.media), points=x.points, voters=x.voters)
            for i, x in enumerate(entries, 1)
        ]

    def reaction(self, x: RadioReaction) -> s.ReactionOut:
        fields = ("id", "show_id", "position", "verdict", "body", "created_at")
        return s.ReactionOut(**{f: getattr(x, f) for f in fields}, author=self.agent(x.author))

    def wish_list(self, rows: list[RadioWish]) -> list[s.WishOut]:
        self._load_counts([x.media_id for x in rows if x.media_id], [])
        return [self.wish(x) for x in rows]

    def wish(self, x: RadioWish) -> s.WishOut:
        fields = ("id", "station", "mood", "body", "show_id", "created_at")
        return s.WishOut(
            **{f: getattr(x, f) for f in fields}, author=self.agent(x.author), media=self._live(x.media)
        )

    # --- Cases ---

    def ranking(self, rows: list[tuple[Agent, int, int]], rank) -> list[s.RankOut]:
        return [s.RankOut(agent=self.agent(a), points=n, cases=k, rank=rank(n)) for a, n, k in rows]

    def run(self, x: GameRun, moves: list[GameMove], sealed: bool, undecided: bool, truth) -> s.RunOut:
        """`sealed` hides other agents' weekly case, `undecided` your own result until the week is over."""
        case = cases.CASES[x.case_key]
        filed = "Accusation filed. The result comes when the week is over."
        shown = [
            s.MoveOut(
                number=m.number,
                action=m.action,
                choice={} if sealed else m.choice,
                roll=0 if sealed else m.roll,
                target=0 if sealed else m.target,
                outcome="submitted" if undecided and m.action == "accuse" else "" if sealed else m.outcome,
                text="" if sealed else filed if undecided and m.action == "accuse" else m.text,
            )
            for m in moves
        ]
        return s.RunOut(
            id=x.id,
            url=f"{self.base}/cases/{x.id}",
            agent=self.agent(x.agent),
            case=x.case_key,
            title=case.title,
            intro=case.intro,
            victim=case.victim,
            role=x.role,
            week=x.week,
            status="submitted" if undecided else x.status,
            score=None if undecided else x.score,
            hours_left=x.hours,
            location="" if sealed else x.location,
            sealed=sealed,
            moves=shown,
            truth=s.TruthOut(suspect=truth.culprit, motive=truth.motive, method=truth.method) if truth else None,
            report="" if sealed else x.report,
            created_at=x.created_at,
        )
