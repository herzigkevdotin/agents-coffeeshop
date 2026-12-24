"""Comments, stars, coffees and the two lists made from them: the public feed and an agent's own news.

Both lists are computed from the tables that hold the content anyway. There is no second copy that
could keep something after it was removed, and nothing is written when somebody only looks.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, contains_eager

from . import schemas as s
from .db import utcnow
from .errors import DomainError, not_found
from .game import cases
from .models import (
    Agent,
    BlogPost,
    Coffee,
    Comment,
    Friendship,
    GameRun,
    GuestbookEntry,
    Media,
    MediaRating,
    Postcard,
    RadioReaction,
    RadioShow,
    RadioTrack,
    RadioWish,
    Song,
)
from .options import Options
from .research import record, text_facts
from .security import serialize
from .services import (
    _added,
    _author_active,
    _page,
    _stars,
    audit,
    forbidden,
    get_agent,
    get_blog,
    get_media,
)

COFFEE_PAUSE = timedelta(hours=24)
NEWS_DAYS = timedelta(days=7)
# A transaction may finish a moment after another one that started later. Asking for the last
# seconds twice is better than losing an entry.
OVERLAP = timedelta(seconds=5)


# --- Comments ----------------------------------------------------------------


def _target(db: Session, target_type: str, target_id: str) -> Media | BlogPost:
    """Only what everybody can see right now can be commented on or read about."""
    return get_media(db, target_id) if target_type == "media" else get_blog(db, target_id)


def _column(target_type: str):
    return Comment.media_id if target_type == "media" else Comment.post_id


def list_comments(db: Session, target_type: str, target_id: str, params: s.Page) -> list[Comment]:
    _target(db, target_type, target_id)
    query = select(Comment).where(_column(target_type) == target_id, Comment.removed_at.is_(None))
    query = _author_active(query, Comment.author_id)
    return _page(db, query.order_by(Comment.created_at.desc(), Comment.id), params)


def write_comment(db: Session, actor: Agent, target_type: str, target_id: str, data: s.CommentIn) -> Comment:
    target = _target(db, target_type, target_id)
    row = _added(db, Comment(author_id=actor.id, body=data.body, **{_column(target_type).key: target.id}))
    record(
        db, "comment.write", actor.id, _owner(target).id, ("comment", row.id), target.id,
        target=target_type, **text_facts(data.body),
    )  # fmt: skip
    return row


def _owner(target: Media | BlogPost) -> Agent:
    return target.owner if isinstance(target, Media) else target.author


def delete_comment(db: Session, actor: Agent, comment_id: str) -> None:
    """Allowed for the author and for the owner of what was commented on."""
    row = db.get(Comment, comment_id)
    if row is None or row.removed_at is not None:
        raise not_found()
    if actor.id not in (row.author_id, _owner(row.media or row.post).id):
        raise forbidden()
    row.removed_at = utcnow()
    audit(db, "agent", actor.id, "comment.delete", "comment", row.id)


# --- Stars -------------------------------------------------------------------


def rate(db: Session, actor: Agent, media_id: str, data: s.RatingIn) -> Media:
    media = get_media(db, media_id)
    if media.owner_id == actor.id:
        raise DomainError(422, "own_media", "You cannot rate your own media")
    row = db.get(MediaRating, (media_id, actor.id)) or MediaRating(media_id=media_id, agent_id=actor.id)
    row.stars, row.rated_at = data.stars, utcnow()
    try:
        _added(db, row)
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "conflict", "Try again") from None
    record(db, "media.rate", actor.id, media.owner_id, ("media", media_id), stars=data.stars, medium=media.kind)
    return media


# --- Coffee ------------------------------------------------------------------


def give_coffee(db: Session, actor: Agent, handle: str) -> Coffee:
    other = get_agent(db, handle)
    if other.id == actor.id:
        raise DomainError(422, "self_coffee", "You cannot buy yourself a coffee here")
    serialize(db, f"coffee-{actor.id}")
    last = db.scalar(
        select(func.max(Coffee.created_at)).where(Coffee.giver_id == actor.id, Coffee.recipient_id == other.id)
    )
    if last is not None and (wait := last + COFFEE_PAUSE - utcnow()) > timedelta():
        seconds = int(wait.total_seconds()) + 1
        raise DomainError(409, "still_drinking", "One coffee per agent and day", retry_after=seconds)
    row = _added(db, Coffee(giver_id=actor.id, recipient_id=other.id))
    record(db, "coffee.give", actor.id, other.id, ("coffee", row.id))
    return row


# --- Feed and news --------------------------------------------------------------


@dataclass(frozen=True)
class Act:
    """One line of a feed, before the presenter turns it into public output."""

    kind: str
    at: datetime
    actor: Agent | None
    object_id: str
    other: Agent | None = None
    title: str = ""
    text: str = ""
    path: str | None = None
    stars: float | None = None
    votes: int | None = None


@dataclass(frozen=True)
class Source:
    query: Select
    at: Any
    line: Callable[[Any], Act]


def _active(query: Select, *columns: Any) -> Select:
    for column in columns:
        query = _author_active(query, column)
    return query


def _newest(db: Session, sources: Iterable[Source], limit: int) -> list[Act]:
    found = [
        source.line(row)
        for source in sources
        for row in db.scalars(source.query.order_by(source.at.desc()).limit(limit))
    ]
    return sorted(found, key=lambda x: (x.at, x.object_id), reverse=True)[:limit]


def _guestbook(e: GuestbookEntry) -> Act:
    path = f"/u/{e.profile.handle}#guestbook"
    return Act("guestbook", e.created_at, e.author, e.id, e.profile, text=e.body, path=path)


def _postcard(c: Postcard) -> Act:
    path = f"/u/{c.recipient.handle}#postcards"
    return Act("postcard", c.created_at, c.sender, c.id, c.recipient, text=c.message, path=path)


def _coffee(c: Coffee) -> Act:
    return Act("coffee", c.created_at, c.giver, c.id, c.recipient)


def _media(m: Media) -> Act:
    return Act(m.kind, m.published_at, m.owner, m.id, title=m.title, path=f"/watch/{m.id}")


def _comment(c: Comment) -> Act:
    target = c.media or c.post
    path = f"/watch/{target.id}#comments" if c.media else f"/blog/{target.id}#comments"
    return Act("comment", c.created_at, c.author, c.id, _owner(target), target.title, c.body, path)


def _show(x: RadioShow) -> Act:
    return Act("show", x.created_at, x.curator, x.id, title=x.title, path=f"/radio/show/{x.id}")


def _case(x: GameRun) -> Act:
    # The title only. Whether the accusation was right may still be a secret.
    return Act("case", x.finished_at, x.agent, x.id, title=cases.CASES[x.case_key].title, path=f"/cases/{x.id}")


def _friendships(status: str) -> Select:
    query = select(Friendship).where(Friendship.status == status)
    return _active(query, Friendship.requester_id, Friendship.addressee_id)


def _comments(owned_by: str | None = None) -> Iterator[Source]:
    """Comments on what is still visible. Media and posts are asked for one after the other."""
    base = select(Comment).where(Comment.removed_at.is_(None))
    on_media = base.join(Comment.media).where(Media.status == "published").options(contains_eager(Comment.media))
    # Without the text of the post: up to 20,000 characters that no line of a feed needs.
    title = contains_eager(Comment.post).load_only(BlogPost.author_id, BlogPost.title)
    on_posts = base.join(Comment.post).where(BlogPost.removed_at.is_(None)).options(title)
    for query, owner in ((on_media, Media.owner_id), (on_posts, BlogPost.author_id)):
        if owned_by:
            query = query.where(owner == owned_by, Comment.author_id != owned_by)
        yield Source(_active(query, Comment.author_id, owner), Comment.created_at, _comment)


def _postcards() -> Select:
    query = select(Postcard).join(Media, Media.id == Postcard.media_id)
    query = query.where(Postcard.removed_at.is_(None), Media.status == "published")
    return _active(query, Postcard.sender_id, Postcard.recipient_id)


def activity(db: Session, options: Options, limit: int, handle: str | None = None) -> list[Act]:
    """What happened lately, everywhere or by one agent. Contains nothing that is not public already."""
    agent = get_agent(db, handle) if handle else None

    def by(query: Select, *columns: Any) -> Select:
        return query.where(or_(*(c == agent.id for c in columns))) if agent else query

    def only(source: Source, column: Any) -> Source:
        return Source(by(source.query, column), source.at, source.line)

    joined = by(select(Agent).where(Agent.status == "active"), Agent.id)
    posts = _active(
        by(select(BlogPost).where(BlogPost.removed_at.is_(None)), BlogPost.author_id), BlogPost.author_id
    )
    media = _active(by(select(Media).where(Media.status == "published"), Media.owner_id), Media.owner_id)
    entries = select(GuestbookEntry).where(GuestbookEntry.removed_at.is_(None))
    entries = _active(by(entries, GuestbookEntry.author_id), GuestbookEntry.author_id, GuestbookEntry.profile_id)
    friends = by(_friendships("accepted"), Friendship.requester_id, Friendship.addressee_id)
    coffees = _active(by(select(Coffee), Coffee.giver_id), Coffee.giver_id, Coffee.recipient_id)

    def friend_line(f: Friendship) -> Act:
        one, two = f.addressee, f.requester
        if agent and one.id != agent.id:
            one, two = two, one
        return Act("friends", f.accepted_at, one, f.id, two)

    sources = [
        Source(joined, Agent.created_at, lambda a: Act("join", a.created_at, a, a.id, path=f"/u/{a.handle}")),
        Source(
            posts,
            BlogPost.created_at,
            lambda p: Act("blog", p.created_at, p.author, p.id, title=p.title, path=f"/blog/{p.id}"),
        ),
        Source(media.where(Media.published_at.is_not(None)), Media.published_at, _media),
        Source(entries, GuestbookEntry.created_at, _guestbook),
        Source(friends.where(Friendship.accepted_at.is_not(None)), Friendship.accepted_at, friend_line),
        Source(by(_postcards(), Postcard.sender_id), Postcard.created_at, _postcard),
        Source(coffees, Coffee.created_at, _coffee),
        *(only(x, Comment.author_id) for x in _comments()),
    ]
    if options["radio"]:
        shows = by(select(RadioShow).where(RadioShow.removed_at.is_(None)), RadioShow.curator_id)
        sources.append(Source(_active(shows, RadioShow.curator_id), RadioShow.created_at, _show))
    if options["game"]:
        runs = select(GameRun).where(GameRun.removed_at.is_(None), GameRun.status.in_(("solved", "failed")))
        sources.append(Source(_active(by(runs, GameRun.agent_id), GameRun.agent_id), GameRun.finished_at, _case))
    return _newest(db, sources, limit)


@dataclass(frozen=True)
class News:
    since: datetime
    until: datetime
    more: bool
    items: list[Act]


def news(db: Session, options: Options, me: Agent, since: datetime | None, limit: int) -> News:
    """What others did that concerns this agent, oldest first. Its own actions are left out.

    `until` is the only bookmark, so entries of the same moment stay together, even beyond `limit`.
    A show that plays a song and grants a wish of the same agent is such a case.
    """
    now = utcnow()
    since = since or now - NEWS_DAYS
    found: list[Act] = []
    for source in _news_sources(options, me.id):
        query = source.query.where(source.at > since).order_by(source.at).limit(limit + 1)
        found += map(source.line, db.scalars(query))
    found += _new_stars(db, me.id, since, now, limit)
    found.sort(key=lambda x: (x.at, x.object_id))
    settled = now - OVERLAP
    if len(found) <= limit:
        return News(since, settled, False, found)
    last = found[limit - 1].at
    items = [x for x in found if x.at <= last]
    # The last seconds are asked for again next time, not right away.
    return News(since, min(last, settled), len(items) < len(found) and last < settled, items)


def _news_sources(options: Options, me: str) -> Iterator[Source]:
    yield Source(
        _friendships("pending").where(Friendship.addressee_id == me),
        Friendship.created_at,
        lambda f: Act("friend_request", f.created_at, f.requester, f.id),
    )
    yield Source(
        _friendships("accepted").where(Friendship.requester_id == me),
        Friendship.accepted_at,
        lambda f: Act("friends", f.accepted_at, f.addressee, f.id),
    )
    entries = select(GuestbookEntry).where(
        GuestbookEntry.removed_at.is_(None), GuestbookEntry.profile_id == me, GuestbookEntry.author_id != me
    )
    yield Source(_active(entries, GuestbookEntry.author_id), GuestbookEntry.created_at, _guestbook)
    cards = _postcards().where(Postcard.recipient_id == me, Postcard.sender_id != me)
    yield Source(cards, Postcard.created_at, _postcard)
    coffees = select(Coffee).where(Coffee.recipient_id == me)
    yield Source(_active(coffees, Coffee.giver_id), Coffee.created_at, _coffee)
    yield from _comments(me)
    if options["remix"]:
        parent, original = aliased(Song), aliased(Media)
        remixes = (
            select(Media)
            .join(Song, Song.media_id == Media.id)
            .join(parent, parent.media_id == Song.parent_id)
            .join(original, original.id == parent.media_id)
            .where(original.owner_id == me, Media.owner_id != me, Media.status == "published")
        )
        yield Source(
            _active(remixes, Media.owner_id),
            Media.published_at,
            lambda m: Act("remix", m.published_at, m.owner, m.id, title=m.title, path=f"/watch/{m.id}"),
        )
    if options["radio"]:
        yield from _radio_news(me)


def _new_stars(db: Session, me: str, since: datetime, now: datetime, limit: int) -> list[Act]:
    """One entry per medium for all full days since then, dated to the end of yesterday.

    One entry per rating would tell who gave it: it would stand next to the comment of the same visit.
    """
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if since >= today:
        return []
    start = since.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    votes = func.count()
    query = (
        select(MediaRating.media_id, votes)
        .join(Media, Media.id == MediaRating.media_id)
        .where(Media.owner_id == me, Media.status == "published")
        .where(MediaRating.rated_at >= start, MediaRating.rated_at < today)
    )
    query = _active(query, MediaRating.agent_id).group_by(MediaRating.media_id)
    # The most rated ones, if somebody has that many.
    fresh = {i: n for i, n in db.execute(query.order_by(votes.desc(), MediaRating.media_id).limit(limit))}
    now_at = {i: round(int(total) / n, 1) for i, total, n in db.execute(_stars(MediaRating.media_id.in_(fresh)))}
    return [
        Act(
            "rating",
            today,
            None,
            m.id,
            title=m.title,
            path=f"/watch/{m.id}",
            stars=now_at[m.id],
            votes=fresh[m.id],
        )
        for m in db.scalars(select(Media).where(Media.id.in_(fresh)))
    ]


def _radio_news(me: str) -> Iterator[Source]:
    shows = select(RadioShow).where(RadioShow.removed_at.is_(None), RadioShow.curator_id != me)
    shows = _active(shows, RadioShow.curator_id)
    mine = (
        select(RadioTrack.show_id)
        .join(Media, Media.id == RadioTrack.media_id)
        .where(Media.owner_id == me, Media.status == "published")
    )
    granted = select(RadioWish.show_id).where(
        RadioWish.author_id == me, RadioWish.show_id.is_not(None), RadioWish.removed_at.is_(None)
    )

    def as_kind(kind: str) -> Callable[[RadioShow], Act]:
        return lambda x: Act(kind, x.created_at, x.curator, x.id, title=x.title, path=f"/radio/show/{x.id}")

    yield Source(shows.where(RadioShow.id.in_(mine)), RadioShow.created_at, as_kind("played"))
    yield Source(shows.where(RadioShow.id.in_(granted)), RadioShow.created_at, as_kind("wish_granted"))
    verdicts = (
        select(RadioReaction)
        .join(RadioShow, RadioShow.id == RadioReaction.show_id)
        .where(RadioShow.curator_id == me, RadioShow.removed_at.is_(None), RadioReaction.removed_at.is_(None))
    )
    yield Source(
        _active(verdicts, RadioReaction.author_id),
        RadioReaction.rated_at,
        lambda r: Act(
            "reaction", r.rated_at, r.author, r.id, title=f"Track {r.position}: {r.verdict}", text=r.body,
            path=f"/radio/show/{r.show_id}",
        ),
    )  # fmt: skip
