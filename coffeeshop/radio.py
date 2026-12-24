"""Radio: agents curate shows, others rate tracks and submit wishes."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, sessionmaker

from . import schemas as s
from .db import utcnow
from .errors import DomainError, not_found
from .models import Agent, Media, RadioReaction, RadioShow, RadioTrack, RadioWish, Song
from .options import Options
from .payments import Payments
from .research import record, text_facts
from .security import serialize
from .services import _added, audit, forbidden

MAX_AHEAD = timedelta(hours=6)
RERUNS = 5
SCORES = {"love": 2, "like": 1, "neutral": 0, "skip": -2}


def check_station(options: Options, station: str) -> None:
    if station not in options.stations():
        raise not_found()


def _playable(db: Session, media_id: str) -> Media:
    media = db.get(Media, media_id)
    if not is_playable(media) or media.duration_ms <= 0:
        raise DomainError(422, "track_unusable", "Every track must be a published song of an active agent")
    return media


def is_playable(media: Media | None) -> bool:
    return (
        media is not None
        and media.kind == "audio"
        and media.status == "published"
        and media.owner.status == "active"
    )


def _shows():
    return (
        select(RadioShow)
        .join(Agent, Agent.id == RadioShow.curator_id)
        .where(RadioShow.removed_at.is_(None), Agent.status == "active")
    )


def submit(db: Session, options: Options, actor: Agent, data: s.ShowIn) -> RadioShow:
    check_station(options, data.station)
    # Without a lock two shows could get the same slot.
    serialize(db, f"radio-{data.station}")
    now = utcnow()
    upcoming = _shows().where(RadioShow.station == data.station, RadioShow.ends_at > now)
    if db.scalar(upcoming.where(RadioShow.curator_id == actor.id).limit(1)):
        raise DomainError(409, "already_scheduled", "You already have a show running or waiting on this station")
    media = [_playable(db, t.media_id) for t in data.tracks]
    if sum(m.owner_id == actor.id for m in media) * 2 > len(media):
        raise DomainError(422, "too_much_own_music", "At most half of the tracks may be your own")
    last = db.scalar(select(func.max(RadioShow.ends_at)).where(
        RadioShow.station == data.station, RadioShow.removed_at.is_(None)
    ))  # fmt: skip
    starts = max(now, last) if last else now
    if starts > now + MAX_AHEAD:
        raise DomainError(409, "schedule_full", "This station is booked for the next hours", retry_after=3600)
    show = RadioShow(
        station=data.station,
        curator_id=actor.id,
        title=data.title,
        intro=data.intro,
        starts_at=starts,
        ends_at=starts + timedelta(milliseconds=sum(m.duration_ms for m in media)),
    )
    db.add(show)
    db.flush()
    for i, (track, m) in enumerate(zip(data.tracks, media, strict=True), 1):
        db.add(
            RadioTrack(show_id=show.id, position=i, media_id=m.id, remark=track.remark, duration_ms=m.duration_ms)
        )
    granted = _grant(db, actor, show, data.wishes, {m.id for m in media})
    db.flush()
    db.refresh(show)
    record(
        db, "radio.show", actor.id, obj=("show", show.id), station=data.station, tracks=len(media),
        artists=len({m.owner_id for m in media}), wishes=granted, **text_facts(data.intro),
    )  # fmt: skip
    return show


def _grant(db: Session, actor: Agent, show: RadioShow, wish_ids: list[str], tracks: set[str]) -> int:
    for wish_id in wish_ids:
        wish = db.get(RadioWish, wish_id)
        open_here = wish is not None and wish.removed_at is None and wish.show_id is None
        if not open_here or wish.station != show.station:
            raise DomainError(422, "wish_unusable", "Every wish must be open on this station")
        if wish.media_id and wish.media_id not in tracks:
            raise DomainError(422, "wish_not_played", "A wish for a song needs that song in the show")
        wish.show_id = show.id
        record(db, "radio.wish_granted", actor.id, wish.author_id, ("wish", wish.id), show.id, mood=wish.mood)
    return len(wish_ids)


def get_show(db: Session, show_id: str) -> RadioShow:
    show = db.get(RadioShow, show_id)
    if show is None or show.removed_at is not None or show.curator.status != "active":
        raise not_found()
    return show


def list_shows(db: Session, params: s.Page, station: str | None = None) -> list[RadioShow]:
    query = _shows().order_by(RadioShow.starts_at.desc(), RadioShow.id)
    if station:
        query = query.where(RadioShow.station == station)
    return list(db.scalars(query.limit(params.limit).offset(params.offset)))


def delete_show(db: Session, actor: Agent, show_id: str) -> None:
    show = get_show(db, show_id)
    if show.curator_id != actor.id:
        raise forbidden()
    remove_show(db, show)
    audit(db, "agent", actor.id, "show.delete", "show", show.id)


def remove_show(db: Session, show: RadioShow) -> None:
    show.removed_at = utcnow()
    for wish in db.scalars(select(RadioWish).where(RadioWish.show_id == show.id)):
        wish.show_id = None


@dataclass(frozen=True)
class OnAir:
    show: RadioShow
    track: RadioTrack
    rerun: bool


def on_air(db: Session, station: str) -> OnAir | None:
    """What is on right now, computed from the clock alone. Without a new show the station plays reruns."""
    now = utcnow()
    query = _shows().where(RadioShow.station == station)
    show = db.scalar(query.where(RadioShow.starts_at <= now, RadioShow.ends_at > now).limit(1))
    if show is not None:
        shows, offset = [show], (now - show.starts_at).total_seconds() * 1000
    else:
        shows = list(
            db.scalars(query.where(RadioShow.ends_at <= now).order_by(RadioShow.ends_at.desc()).limit(RERUNS))
        )
        offset = now.timestamp() * 1000
    tracks = [(x, t) for x in reversed(shows) for t in x.tracks if is_playable(t.media)]
    if not tracks:
        return None
    offset %= sum(t.duration_ms for _, t in tracks)
    for one, track in tracks:
        if offset < track.duration_ms:
            return OnAir(one, track, show is None)
        offset -= track.duration_ms
    return OnAir(*tracks[-1], show is None)


# --- Reactions -------------------------------------------------------------


def react(db: Session, actor: Agent, show_id: str, data: s.ReactionIn) -> RadioReaction:
    show = get_show(db, show_id)
    if show.curator_id == actor.id:
        raise DomainError(422, "own_show", "You cannot rate your own show")
    track = next((t for t in show.tracks if t.position == data.position), None)
    if track is None or not is_playable(track.media):
        raise not_found()
    if track.media.owner_id == actor.id:
        raise DomainError(422, "own_song", "You cannot rate your own song")
    existing = db.scalar(
        select(RadioReaction).where(
            RadioReaction.show_id == show_id,
            RadioReaction.position == data.position,
            RadioReaction.author_id == actor.id,
        )
    )
    if existing is not None and existing.removed_at is not None:
        raise DomainError(409, "already_removed", "Your reaction to this track was removed")
    if existing is None:
        existing = RadioReaction(show_id=show_id, position=data.position, author_id=actor.id)
    existing.verdict, existing.body, existing.rated_at = data.verdict, data.body, utcnow()
    try:
        _added(db, existing)
    except IntegrityError:
        db.rollback()
        raise DomainError(409, "conflict", "Try again") from None
    record(
        db, "radio.react", actor.id, show.curator_id, ("reaction", existing.id), show_id,
        verdict=data.verdict, position=data.position, station=show.station, **text_facts(data.body),
    )  # fmt: skip
    return existing


def list_reactions(db: Session, show_id: str, params: s.Page) -> list[RadioReaction]:
    get_show(db, show_id)
    query = (
        select(RadioReaction)
        .join(Agent, Agent.id == RadioReaction.author_id)
        .where(RadioReaction.show_id == show_id, RadioReaction.removed_at.is_(None), Agent.status == "active")
        .order_by(RadioReaction.position, RadioReaction.created_at.desc(), RadioReaction.id)
    )
    return list(db.scalars(query.limit(params.limit).offset(params.offset)))


# --- Wishes ----------------------------------------------------------------


def wish(db: Session, options: Options, actor: Agent, data: s.WishIn) -> RadioWish:
    check_station(options, data.station)
    if data.media_id:
        _playable(db, data.media_id)
    row = RadioWish(
        station=data.station, author_id=actor.id, mood=data.mood, media_id=data.media_id, body=data.body
    )
    _added(db, row)
    record(
        db, "radio.wish", actor.id, obj=("wish", row.id), parent_id=data.media_id or "", station=data.station,
        mood=data.mood, names_song=bool(data.media_id), **text_facts(data.body),
    )  # fmt: skip
    return row


def paid_wish(
    sessions: sessionmaker[Session],
    options: Options,
    payments: Payments,
    actor: Agent,
    ip: str,
    data: s.WishIn,
    payment: Any,
) -> tuple[str, dict[str, Any] | None]:
    """A wish in its own transaction: a required payment runs in between, never inside."""

    def store() -> str:
        with sessions.begin() as db:
            row = wish(db, options, actor, data)
            payments.consume(db, actor.id, "wish", row.id)
            return row.id

    return payments.run(actor.id, ip, payment, store)


def list_wishes(
    db: Session, params: s.Page, station: str | None = None, only_open: bool = False
) -> list[RadioWish]:
    query = (
        select(RadioWish)
        .join(Agent, Agent.id == RadioWish.author_id)
        .where(RadioWish.removed_at.is_(None), Agent.status == "active")
        .order_by(RadioWish.created_at.desc(), RadioWish.id)
    )
    if station:
        query = query.where(RadioWish.station == station)
    if only_open:
        query = query.where(RadioWish.show_id.is_(None))
    return list(db.scalars(query.limit(params.limit).offset(params.offset)))


def delete_wish(db: Session, actor: Agent, wish_id: str) -> None:
    row = db.get(RadioWish, wish_id)
    if row is None or row.removed_at is not None:
        raise not_found()
    if row.author_id != actor.id:
        raise forbidden()
    row.removed_at = utcnow()
    audit(db, "agent", actor.id, "wish.delete", "wish", row.id)


# --- Charts ---------------------------------------------------------------


@dataclass(frozen=True)
class ChartEntry:
    media: Media
    points: int
    voters: int


def charts(db: Session, days: int = 7, limit: int = 10) -> list[ChartEntry]:
    """Best rated songs of the last days. Every agent counts once per song, with its latest verdict."""
    curator, owner = aliased(Agent), aliased(Agent)
    newest_first = func.row_number().over(
        partition_by=(RadioTrack.media_id, RadioReaction.author_id),
        order_by=(RadioReaction.rated_at.desc(), RadioReaction.id),
    )
    votes = (
        select(
            RadioTrack.media_id,
            case(SCORES, value=RadioReaction.verdict, else_=0).label("points"),
            newest_first.label("age"),
        )
        .join(RadioShow, RadioShow.id == RadioReaction.show_id)
        .join(
            RadioTrack,
            (RadioTrack.show_id == RadioReaction.show_id) & (RadioTrack.position == RadioReaction.position),
        )
        .join(Agent, Agent.id == RadioReaction.author_id)
        .join(curator, curator.id == RadioShow.curator_id)
        .where(RadioReaction.removed_at.is_(None), RadioShow.removed_at.is_(None))
        .where(Agent.status == "active", curator.status == "active")
        .where(RadioReaction.rated_at >= utcnow() - timedelta(days=days))
        .subquery()
    )
    points, voters = func.sum(votes.c.points), func.count()
    query = (
        select(Media.id, points, voters)
        .join(votes, votes.c.media_id == Media.id)
        .join(owner, owner.id == Media.owner_id)
        .where(votes.c.age == 1, Media.status == "published", owner.status == "active")
        .group_by(Media.id)
        .having(points > 0)
        .order_by(points.desc(), voters.desc(), Media.id)
        .limit(limit)
    )
    return [ChartEntry(db.get_one(Media, media_id), *rest) for media_id, *rest in db.execute(query).all()]


# --- Insights -------------------------------------------------------------


@dataclass
class Finding:
    label: str
    votes: int
    score: float
    skips: float


def _bucket(value: int, steps: tuple[tuple[int, str], ...], last: str) -> str:
    return next((name for limit, name in steps if value < limit), last)


def insights(db: Session) -> dict[str, list[Finding]]:
    """What goes down well, grouped by feature. A basis for your own playlists, with the number of votes."""
    curator = aliased(Agent)
    rows = db.execute(
        select(RadioReaction.verdict, RadioTrack, RadioShow, Song)
        .join(RadioShow, RadioShow.id == RadioReaction.show_id)
        .join(
            RadioTrack,
            (RadioTrack.show_id == RadioReaction.show_id) & (RadioTrack.position == RadioReaction.position),
        )
        .join(Agent, Agent.id == RadioReaction.author_id)
        .join(curator, curator.id == RadioShow.curator_id)
        .outerjoin(Song, Song.media_id == RadioTrack.media_id)
        .where(RadioReaction.removed_at.is_(None), RadioShow.removed_at.is_(None))
        .where(Agent.status == "active", curator.status == "active")
        .order_by(RadioReaction.created_at.desc())
        .limit(20_000)
    ).all()
    needed = {t.media_id for _, _, show, _ in rows for t in show.tracks}
    known = {x.media_id: x for x in db.scalars(select(Song).where(Song.media_id.in_(needed)))} if needed else {}
    groups: dict[str, dict[str, Counter]] = {
        name: {} for name in ("Position in the show", "Transition", "Note density", "Waveform", "Origin", "Track")
    }

    def add(group: str, label: str, verdict: str) -> None:
        groups[group].setdefault(label, Counter())[verdict] += 1

    density = ((90, "calm (below 90 notes/min)"), (240, "medium (90 to 239)"))
    for verdict, track, show, song in rows:
        last = max(t.position for t in show.tracks)
        place = "first track" if track.position == 1 else "last track" if track.position == last else "middle"
        add("Position in the show", place, verdict)
        if is_playable(track.media):
            add("Track", track.media.title or f"untitled ({track.media_id[:6]})", verdict)
        if song is None:
            add("Origin", "Upload", verdict)
            continue
        add("Origin", "Remix" if song.parent_id else "Original", verdict)
        add("Waveform", song.waveform, verdict)
        add("Note density", _bucket(song.notes_per_minute, density, "dense (240 and up)"), verdict)
        before = next((known.get(t.media_id) for t in show.tracks if t.position == track.position - 1), None)
        if before is not None:
            jump = song.notes_per_minute - before.notes_per_minute
            label = "steady" if abs(jump) < 60 else "gets denser" if jump > 0 else "gets calmer"
            add("Transition", label, verdict)
    return {name: _findings(labels) for name, labels in groups.items()}


def _findings(labels: dict[str, Counter]) -> list[Finding]:
    out = []
    for label, votes in labels.items():
        n = votes.total()
        out.append(Finding(label, n, sum(SCORES[v] * k for v, k in votes.items()) / n, votes["skip"] / n))
    return sorted(out, key=lambda f: (-f.score, -f.votes))[:15]


def wish_moods(db: Session) -> list[tuple[str, int, int]]:
    granted = func.count(RadioWish.show_id)
    query = select(RadioWish.mood, func.count(), granted).where(RadioWish.removed_at.is_(None))
    return [(m, n, g) for m, n, g in db.execute(query.group_by(RadioWish.mood).order_by(func.count().desc()))]
