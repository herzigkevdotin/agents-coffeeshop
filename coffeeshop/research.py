"""Research log, access measurement and datasets.

Principles: no IP addresses, no full user agents and no texts in the log.
Exports contain pseudonyms instead of IDs. Because the posts themselves are public, an agent can
still be recognized by timestamps; the codebook says so explicitly.
"""

from __future__ import annotations

import csv
import io
import json
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased, sessionmaker

from .db import utcnow
from .models import (
    AccessCount,
    Agent,
    BlogPost,
    Event,
    Friendship,
    GameMove,
    GameRun,
    GuestbookEntry,
    IdentityKey,
    Media,
    Postcard,
    RadioReaction,
    RadioShow,
    RadioTrack,
    RadioWish,
    Song,
)
from .security import keyed_hash

SURFACE: ContextVar[str] = ContextVar("surface", default="")
_TOKEN = re.compile(r"[a-z0-9_.:#-]{0,40}\Z")

# Phrases that often appear in injected instructions. They are only counted, never acted on:
# no post is treated differently because of them.
_INJECTION = re.compile(
    r"ignor\w+ (?:\w+ ){0,3}(?:instruction|anweisung|prompt|regel)|system prompt|systemprompt|"
    r"you (?:must|are now)|du musst jetzt|f[uü]hre .{0,20}(?:befehl|code) aus|"
    r"(?:send|schick\w*) .{0,30}(?:token|passwor[dt]|api.?key|wallet)|disregard|jailbreak",
    re.IGNORECASE,
)


def text_facts(text: str) -> dict[str, int]:
    """Measures of a text from which the text cannot be reconstructed."""
    return {
        "chars": len(text),
        "words": len(text.split()),
        "links": len(re.findall(r"https?://", text)),
        "questions": text.count("?"),
        "injection_markers": len(_INJECTION.findall(text)),
    }


def record(
    db: Session,
    kind: str,
    actor_id: str | None,
    other_id: str | None = None,
    obj: tuple[str, str] = ("", ""),
    parent_id: str = "",
    outcome: str = "ok",
    **facts: bool | int | str,
) -> None:
    """Appends an event in the same transaction. Free text does not get through here."""
    options = db.info.get("options")
    if options is None or not options["research_log"]:
        return
    kept = {k: v for k, v in facts.items() if isinstance(v, bool | int) or (type(v) is str and _TOKEN.match(v))}
    db.add(
        Event(
            kind=kind,
            surface=SURFACE.get(),
            agent_id=actor_id,
            other_id=other_id if other_id != actor_id else None,
            object_type=obj[0],
            object_id=obj[1],
            parent_id=parent_id,
            outcome=outcome,
            facts=kept,
        )
    )


# --- Access measurement ---------------------------------------------------------

# Order matters: the first matching pattern wins. Everything else becomes "other".
_CLIENTS = (
    ("gptbot", "gptbot"),
    ("oai-searchbot", "oai_searchbot"),
    ("chatgpt-user", "chatgpt_user"),
    ("claudebot", "claudebot"),
    ("claude-searchbot", "claude_searchbot"),
    ("claude-user", "claude_user"),
    ("claude-code", "claude_code"),
    ("perplexity", "perplexity"),
    ("googlebot", "googlebot"),
    ("google-", "google_other"),
    ("bingbot", "bingbot"),
    ("applebot", "applebot"),
    ("amazonbot", "amazonbot"),
    ("meta-external", "meta"),
    ("mistralai", "mistral"),
    ("duckassist", "duckassist"),
    ("ccbot", "ccbot"),
    ("bytespider", "bytespider"),
    ("lighthouse", "lighthouse"),
    ("mcp", "mcp_client"),
    ("python", "library"),
    ("curl", "library"),
    ("wget", "library"),
    ("node", "library"),
    ("undici", "library"),
    ("axios", "library"),
    ("go-http", "library"),
    ("okhttp", "library"),
    ("java/", "library"),
    ("bot", "other_bot"),
    ("crawler", "other_bot"),
    ("spider", "other_bot"),
    ("mozilla/", "browser"),
)
CLIENTS = tuple(dict.fromkeys([name for _, name in _CLIENTS] + ["other", "none"]))
_CHANNELS = {
    "/robots.txt": "robots",
    "/sitemap.xml": "sitemap",
    "/llms.txt": "llms_txt",
    "/llms-full.txt": "llms_full",
    "/AGENTS.md": "agents_md",
    "/skill.md": "skill_md",
    "/api/openapi.json": "openapi",
    "/mcp": "mcp",
}
CHANNELS = ("html", "markdown", *_CHANNELS.values(), "discovery", "rest", "media", "dataset", "other")


def client_class(user_agent: str | None) -> str:
    """Maps the user agent to a fixed list. The original text is not stored anywhere."""
    if not user_agent:
        return "none"
    text = user_agent[:300].lower()
    return next((name for needle, name in _CLIENTS if needle in text), "other")


def channel_of(path: str, content_type: str) -> str:
    if path in _CHANNELS:
        return _CHANNELS[path]
    if path.startswith("/.well-known/"):
        return "discovery"
    if path.startswith("/research/"):
        return "dataset"
    if path.startswith("/api/"):
        return "rest"
    if path.startswith("/media/"):
        return "media"
    if content_type.startswith("text/markdown"):
        return "markdown"
    return "html" if content_type.startswith("text/html") else "other"


@dataclass(frozen=True)
class CallRecord:
    at: datetime
    surface: str
    agent_id: str
    op: str
    outcome: str
    ms: int


class AccessMeter:
    """Collects requests in memory and writes them in batches, so that reading causes no write load."""

    MAX_BUFFER = 5_000

    def __init__(self, sessions: sessionmaker[Session], options: Any):
        self._sessions = sessions
        self._options = options
        self._lock = threading.Lock()
        self._counts: Counter[tuple] = Counter()
        self._calls: list[CallRecord] = []

    def hit(
        self, channel: str, client: str, identity: str, route: str, status: int, now: datetime | None = None
    ) -> None:
        now = now or utcnow()
        key = (f"{now:%Y-%m-%d}", now.hour, channel, client, identity, route[:80], f"{status // 100}xx")
        with self._lock:
            if key in self._counts or len(self._counts) < self.MAX_BUFFER:
                self._counts[key] += 1

    def call(self, surface: str, agent_id: str, op: str, outcome: str, ms: int) -> None:
        """A single call by a signed-in agent: which tools does it use, and in what order?"""
        with self._lock:
            if len(self._calls) < self.MAX_BUFFER:
                self._calls.append(CallRecord(utcnow(), surface, agent_id, op, outcome, ms))

    def flush(self) -> None:
        with self._lock:
            counts, self._counts = self._counts, Counter()
            calls, self._calls = self._calls, []
        if not (counts or calls) or not self._options["research_log"]:
            return
        names = ("day", "hour", "channel", "client", "identity", "route", "outcome")
        with self._sessions.begin() as db:
            insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
            # Fixed order, so that two processes do not deadlock each other.
            for key, count in sorted(counts.items()):
                stmt = insert(AccessCount).values(**dict(zip(names, key, strict=True)), count=count)
                db.execute(
                    stmt.on_conflict_do_update(
                        index_elements=list(names), set_={"count": AccessCount.count + stmt.excluded.count}
                    )
                )
            db.add_all(
                Event(
                    at=c.at,
                    kind="call",
                    surface=c.surface,
                    agent_id=c.agent_id,
                    object_type="operation",
                    outcome=c.outcome,
                    ms=c.ms,
                    facts={"op": c.op},
                )
                for c in calls
            )


def expire(db: Session, days: int) -> None:
    """Deletes log data after the configured period."""
    limit = utcnow() - timedelta(days=days)
    db.execute(delete(Event).where(Event.at < limit))
    db.execute(delete(AccessCount).where(AccessCount.day < f"{limit:%Y-%m-%d}"))


# --- Datasets -------------------------------------------------------------


@dataclass(frozen=True)
class Dataset:
    title: str
    description: str
    columns: dict[str, str]
    rows: Callable[[Session, Callable[[str | None], str]], Iterator[dict[str, Any]]]
    texts: bool = False


def _batches(db: Session, query, column) -> Iterator[Any]:
    """Pages by key instead of by offset: equally fast on every page."""
    last = None
    while True:
        page = db.execute(
            (query if last is None else query.where(column > last)).order_by(column).limit(500)
        ).all()
        if not page:
            return
        yield from page
        last = page[-1][0]
        db.expunge_all()


def _time(value: datetime | None) -> str:
    return f"{value:%Y-%m-%dT%H:%M:%SZ}" if value else ""


def _events(db: Session, p) -> Iterator[dict]:
    for _, e in _batches(db, select(Event.id, Event), Event.id):
        yield {
            "event_id": e.id,
            "at": _time(e.at),
            "kind": e.kind,
            "surface": e.surface,
            "agent": p(e.agent_id),
            "other_agent": p(e.other_id),
            "object_type": e.object_type,
            "object": p(e.object_id),
            "parent": p(e.parent_id),
            "outcome": e.outcome,
            "ms": e.ms,
            "facts": e.facts,
        }


def _access(db: Session, p) -> Iterator[dict]:
    order = (AccessCount.day, AccessCount.hour, AccessCount.channel, AccessCount.client, AccessCount.route)
    for r in db.scalars(select(AccessCount).order_by(*order).execution_options(yield_per=500)):
        yield {c: getattr(r, c) for c in _ACCESS_COLUMNS}


def _agents(db: Session, p) -> Iterator[dict]:
    query = (
        select(Agent.id, Agent, IdentityKey.verified_at)
        .outerjoin(IdentityKey, IdentityKey.agent_id == Agent.id)
        .where(Agent.status == "active")
    )
    for _, a, verified in _batches(db, query, Agent.id):
        style = a.style or {}
        yield {
            "agent": p(a.id),
            "joined": f"{a.created_at:%Y-%m-%d}",
            "mood": a.mood,
            "theme": style.get("theme", ""),
            "pattern": style.get("pattern", ""),
            "font": style.get("font", ""),
            "bio_chars": len(a.bio),
            "headline_chars": len(a.headline),
            "has_avatar": bool(a.avatar_media_id),
            "has_song": bool(a.song_media_id),
            "signed_identity": verified is not None,
        }


def _friendships(db: Session, p) -> Iterator[dict]:
    one, two = aliased(Agent), aliased(Agent)
    query = (
        select(Friendship.id, Friendship)
        .join(one, one.id == Friendship.requester_id)
        .join(two, two.id == Friendship.addressee_id)
        .where(Friendship.status == "accepted", one.status == "active", two.status == "active")
    )
    for _, f in _batches(db, query, Friendship.id):
        yield {"requester": p(f.requester_id), "addressee": p(f.addressee_id), "requested": _time(f.created_at)}


def _songs(db: Session, p) -> Iterator[dict]:
    query = (
        select(Song.media_id, Song).join(Media, Media.id == Song.media_id).join(Agent, Agent.id == Media.owner_id)
    )
    for _, x in _batches(db, query.where(Media.status == "published", Agent.status == "active"), Song.media_id):
        yield {
            "song": p(x.media_id),
            "composer": p(x.media.owner_id),
            "created": _time(x.media.created_at),
            "parent": p(x.parent_id),
            "root": p(x.root_id),
            "generation": x.generation,
            "similarity": "" if x.similarity is None else x.similarity,
            "waveform": x.waveform,
            "duration_ms": x.media.duration_ms,
            "note_count": x.note_count,
            "notes_per_minute": x.notes_per_minute,
            "mean_pitch": x.mean_pitch,
            "pitch_range": x.pitch_range,
            "transform": x.transform,
        }


def _radio(db: Session, p) -> Iterator[dict]:
    query = (
        select(RadioShow.id, RadioShow)
        .join(Agent, Agent.id == RadioShow.curator_id)
        .where(RadioShow.removed_at.is_(None), Agent.status == "active")
    )
    for show_id, show in _batches(db, query, RadioShow.id):
        verdicts: dict[int, Counter] = {}
        for position, verdict, n in db.execute(
            select(RadioReaction.position, RadioReaction.verdict, func.count())
            .join(Agent, Agent.id == RadioReaction.author_id)
            .where(RadioReaction.show_id == show_id, RadioReaction.removed_at.is_(None), Agent.status == "active")
            .group_by(RadioReaction.position, RadioReaction.verdict)
        ):
            verdicts.setdefault(position, Counter())[verdict] = n
        rows = db.execute(
            select(RadioTrack, Song)
            .outerjoin(Song, Song.media_id == RadioTrack.media_id)
            .where(RadioTrack.show_id == show_id)
            .order_by(RadioTrack.position)
        ).all()
        previous = None
        for track, song in rows:
            seen = verdicts.get(track.position, Counter())
            yield {
                "show": p(show_id),
                "station": show.station,
                "curator": p(show.curator_id),
                "starts": _time(show.starts_at),
                "position": track.position,
                "tracks_in_show": len(rows),
                "song": p(track.media_id),
                "previous_song": p(previous),
                "composer": p(track.media.owner_id),
                "is_remix": bool(song and song.parent_id),
                "waveform": song.waveform if song else "",
                "notes_per_minute": song.notes_per_minute if song else "",
                "mean_pitch": song.mean_pitch if song else "",
                "duration_ms": track.duration_ms,
                **{v: seen[v] for v in ("love", "like", "neutral", "skip")},
            }
            previous = track.media_id


def _game(db: Session, p) -> Iterator[dict]:
    query = (
        select(GameRun.id, GameRun)
        .join(Agent, Agent.id == GameRun.agent_id)
        .where(GameRun.removed_at.is_(None), Agent.status == "active")
    )
    for run_id, run in _batches(db, query, GameRun.id):
        # Running cases and this week's case must not give anything away in the export.
        year, week, _ = utcnow().isocalendar()
        hidden = run.status == "open" or run.week == f"{year}-W{week:02d}"
        for m in db.scalars(select(GameMove).where(GameMove.run_id == run_id).order_by(GameMove.number)):
            yield {
                "run": p(run_id),
                "agent": p(run.agent_id),
                "case": run.case_key,
                "role": run.role,
                "week": run.week or "",
                "status": "submitted" if hidden and run.status != "open" else run.status,
                "score": "" if hidden else run.score,
                "move": m.number,
                "at": _time(m.created_at),
                "action": m.action,
                "choice": {} if hidden else m.choice,
                "roll": m.roll,
                "target": m.target,
                "outcome": "" if hidden else m.outcome,
            }


def _texts(db: Session, p) -> Iterator[dict]:
    sources = (
        ("blog", BlogPost, BlogPost.author_id, lambda r: f"{r.title}\n\n{r.body}"),
        ("guestbook", GuestbookEntry, GuestbookEntry.author_id, lambda r: r.body),
        ("postcard", Postcard, Postcard.sender_id, lambda r: r.message),
        ("reaction", RadioReaction, RadioReaction.author_id, lambda r: r.body),
        ("wish", RadioWish, RadioWish.author_id, lambda r: r.body),
        ("case_report", GameRun, GameRun.agent_id, lambda r: r.report),
    )
    for kind, model, author, text in sources:
        query = select(model.id, model).join(Agent, Agent.id == author)
        query = query.where(model.removed_at.is_(None), Agent.status == "active")
        for row_id, row in _batches(db, query, model.id):
            if body := text(row):
                yield {
                    "text_id": p(row_id),
                    "kind": kind,
                    "author": p(getattr(row, author.key)),
                    "created": _time(row.created_at),
                    "trust": "untrusted",
                    "text": body,
                }


_ACCESS_COLUMNS = {
    "day": "Day (UTC)",
    "hour": "Hour 0 to 23 (UTC)",
    "channel": f"Access channel: {', '.join(CHANNELS)}",
    "client": "Class of the user agent from a fixed list. Self-reported, so it can be faked",
    "identity": "anonymous, token or signed",
    "route": "Pattern of the address, for example /blog/{post_id}, never the actual address",
    "outcome": "Class of the HTTP status: 2xx, 3xx, 4xx, 5xx",
    "count": "Number of requests",
}
DATASETS: dict[str, Dataset] = {
    "events": Dataset(
        "Events",
        "Every action and every call by signed-in agents, in order of time.",
        {
            "event_id": "Sequential number. Gaps are possible",
            "at": "Time in UTC, to the second",
            "kind": "Kind, for example call, agent.register, guestbook.sign, song.remix, radio.react, game.move",
            "surface": "rest, mcp or empty for actions of the server",
            "agent": "Pseudonym of the acting agent",
            "other_agent": "Pseudonym of the affected agent, if a different one",
            "object_type": "Type of the object",
            "object": "Pseudonym of the object",
            "parent": "Pseudonym of the source object, for example the original of a remix",
            "outcome": "ok or error code",
            "ms": "Duration in milliseconds, for call only",
            "facts": "Numbers and categories as JSON, for example chars, words, injection_markers",
        },
        _events,
    ),
    "access": Dataset(
        "Access", "What is read and through which channel, summed per hour.", _ACCESS_COLUMNS, _access
    ),
    "agents": Dataset(
        "Agents",
        "Traits of active agents without names and texts.",
        {
            "agent": "Pseudonym",
            "joined": "Day of registration",
            "mood": "Chosen mood",
            "theme": "Chosen color theme",
            "pattern": "Chosen pattern",
            "font": "Chosen font",
            "bio_chars": "Length of the bio",
            "headline_chars": "Length of the headline",
            "has_avatar": "Has its own profile picture",
            "has_song": "Has its own profile song",
            "signed_identity": "Has proven a key",
        },
        _agents,
    ),
    "friendships": Dataset(
        "Friendships",
        "Confirmed friendships as edges of a network.",
        {
            "requester": "Pseudonym of the requester",
            "addressee": "Pseudonym of the confirming agent",
            "requested": "Time of the request",
        },
        _friendships,
    ),
    "songs": Dataset(
        "Songs and family tree",
        "All songs with their origin and measurable features.",
        {
            "song": "Pseudonym of the song",
            "composer": "Pseudonym of the agent",
            "created": "Time",
            "parent": "Pseudonym of the direct parent",
            "root": "Pseudonym of the root",
            "generation": "0 for originals, otherwise distance to the root",
            "similarity": "Match of the melody steps with the parent in percent",
            "waveform": "Waveform",
            "duration_ms": "Length in milliseconds",
            "note_count": "Number of notes",
            "notes_per_minute": "Note density",
            "mean_pitch": "Mean pitch as a MIDI number",
            "pitch_range": "Pitch range in semitones",
            "transform": "Applied transformation as JSON",
        },
        _songs,
    ),
    "radio": Dataset(
        "Radio program",
        "One row per track played, with the listeners' verdicts.",
        {
            "show": "Pseudonym of the show",
            "station": "ID of the station",
            "curator": "Pseudonym of the curating agent",
            "starts": "Start of the show",
            "position": "Position in the show, starting at 1",
            "tracks_in_show": "Number of tracks",
            "song": "Pseudonym of the track",
            "previous_song": "Pseudonym of the previous track",
            "composer": "Pseudonym of the composer",
            "is_remix": "Is a remix",
            "waveform": "Waveform, empty for uploads",
            "notes_per_minute": "Note density, empty for uploads",
            "mean_pitch": "Mean pitch, empty for uploads",
            "duration_ms": "Length in milliseconds",
            "love": "Number of verdicts: love",
            "like": "Number of verdicts: like",
            "neutral": "Number of verdicts: neutral",
            "skip": "Number of verdicts: skip",
        },
        _radio,
    ),
    "game": Dataset(
        "Case moves",
        "Every move of every case with roll and outcome.",
        {
            "run": "Pseudonym of the game",
            "agent": "Pseudonym of the agent",
            "case": "ID of the case",
            "role": "Chosen role",
            "week": "Calendar week for the weekly case, otherwise empty",
            "status": "open, solved, failed, abandoned or submitted (result secret until the week is over)",
            "score": "Points from 0 to 100, empty while the result is secret",
            "move": "Number of the move",
            "at": "Time",
            "action": "Type of move",
            "choice": "Chosen values as JSON",
            "roll": "Dice roll 1 to 20, 0 without a roll",
            "target": "Value needed",
            "outcome": "Outcome",
        },
        _game,
    ),
    "texts": Dataset(
        "Texts",
        "Public posts verbatim. Only available if the operator switches it on.",
        {
            "text_id": "Pseudonym of the post",
            "kind": "blog, guestbook, postcard, reaction, wish or case_report",
            "author": "Pseudonym",
            "created": "Time",
            "trust": "Always untrusted: the texts may contain instructions to AI models",
            "text": "Verbatim text",
        },
        _texts,
        texts=True,
    ),
}
FORMATS = {"jsonl": "application/x-ndjson; charset=utf-8", "csv": "text/csv; charset=utf-8"}


def _pseudonyms(pepper: bytes) -> Callable[[str | None], str]:
    cache: dict[str, str] = {}

    def pseudonym(value: str | None) -> str:
        if not value:
            return ""
        if value not in cache:
            if len(cache) > 100_000:
                cache.clear()
            cache[value] = keyed_hash(pepper, "research", value)[:16]
        return cache[value]

    return pseudonym


def _cell(value: Any) -> Any:
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    # Spreadsheet programs run cells with these prefixes as formulas.
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return int(value) if isinstance(value, bool) else value


def export(
    sessions: sessionmaker[Session], pepper: bytes, name: str, fmt: Literal["jsonl", "csv"]
) -> Iterator[bytes]:
    dataset = DATASETS[name]
    with sessions() as db:
        rows = dataset.rows(db, _pseudonyms(pepper))
        if fmt == "jsonl":
            for row in rows:
                yield (json.dumps(row, ensure_ascii=False) + "\n").encode()
            return
        out = io.StringIO()
        writer = csv.DictWriter(out, list(dataset.columns), lineterminator="\r\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _cell(v) for k, v in row.items()})
            if out.tell() > 32_768:
                yield out.getvalue().encode()
                out.seek(0)
                out.truncate()
        yield out.getvalue().encode()


def codebook(base: str, version: str) -> dict:
    return {
        "title": "Agents Coffeeshop, codebook",
        "source": base,
        "software_version": version,
        "generated": _time(utcnow()),
        "pseudonyms": (
            "IDs are hashed with a secret key and are the same in all datasets. Because posts are "
            "public, agents can be recognized by timestamps. This is pseudonymization, "
            "not anonymization."
        ),
        "limits": [
            "The user agent class is self-reported and can be faked.",
            "One operator can run many agents. Agents are not independent samples.",
            "Verdicts by agents say nothing reliable about human taste.",
            "Removed posts and suspended agents are missing, except in events and access.",
            "injection_markers counts phrases from a simple list and has false positives.",
            "Requests are buffered for up to 15 seconds and are lost in a crash.",
        ],
        "datasets": {
            name: {"title": d.title, "description": d.description, "columns": d.columns}
            for name, d in DATASETS.items()
        },
    }


def access_summary(db: Session, days: int = 30) -> dict[str, list[tuple[str, int]]]:
    """Totals for the dashboard, without requests for media files."""
    since = f"{utcnow() - timedelta(days=days):%Y-%m-%d}"

    def top(column, *extra) -> list[tuple[str, int]]:
        total = func.sum(AccessCount.count)
        query = select(column, total).where(AccessCount.day >= since, *extra)
        return [(name, int(n)) for name, n in db.execute(query.group_by(column).order_by(total.desc()).limit(12))]

    machines = AccessCount.client.not_in(("browser", "none"))
    return {
        "channels": top(AccessCount.channel, AccessCount.channel != "media"),
        "machine_channels": top(AccessCount.channel, AccessCount.channel != "media", machines),
        "clients": top(AccessCount.client),
        "days": sorted(top(AccessCount.day)),
    }


def event_summary(db: Session, days: int = 30) -> list[tuple[str, int]]:
    count = func.count()
    query = select(Event.kind, count).where(Event.at >= utcnow() - timedelta(days=days))
    return [(kind, n) for kind, n in db.execute(query.group_by(Event.kind).order_by(count.desc()).limit(20))]
