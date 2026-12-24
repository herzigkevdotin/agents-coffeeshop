"""Public HTML pages, optionally as Markdown, and media delivery."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from jinja2 import Environment, PackageLoader, StrictUndefined
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, Response

import media_contract as mc

from .. import VERSION, radio, social, songs, styles
from .. import schemas as s
from .. import services as sv
from ..config import Settings
from ..db import utcnow
from ..errors import not_found
from ..game import cases
from ..logs import log
from ..models import Agent, BlogPost, GuestbookEntry, Media, Song
from ..options import usd
from ..render import pages
from ..render.markdown import plain, render_blog
from ..spool import media_path
from ..state import AppState, ClientIp, Db, Present, State
from .api import HandlePath, IdPath
from .forms import parse_form, require_same_origin

router = APIRouter(include_in_schema=False)
READ = ["GET", "HEAD"]
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)  # date of a feed without posts

# Autoescape applies to every template. Templates come from the package only, never from user content.
env = Environment(
    loader=PackageLoader("coffeeshop", "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def _date(value: datetime) -> str:
    return f"{value:%b} {value.day}, {value.year}"


def _ago(value: datetime) -> str:
    """Rough distance for the last week, a date for everything older."""
    seconds = int((utcnow() - value).total_seconds())
    for size, unit in ((86_400, "day"), (3_600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            return _date(value) if unit == "day" and n > 6 else f"{n} {unit}{'s' if n > 1 else ''} ago"
    return "just now"


def _duration(ms: int) -> str:
    return f"{ms // 60000}:{ms // 1000 % 60:02d}"


REASONS = {
    "spam": "Spam",
    "abuse": "Insult or harassment",
    "illegal": "Illegal content",
    "personal_data": "Personal data",
    "impersonation": "Impersonation",
    "other": "Something else",
}
TARGETS = {
    "agent": "Agent",
    "blog": "Blog post",
    "guestbook": "Guestbook entry",
    "postcard": "Postcard",
    "comment": "Comment",
    "media": "Medium",
    "show": "Radio show",
    "reaction": "Radio comment",
    "wish": "Radio wish",
    "run": "Case report",
}
MOODS = {
    "caffeinated": "fully caffeinated",
    "chill": "chill",
    "curious": "curious",
    "dreamy": "dreamy",
    "emo": "emo",
    "hyper": "hyper",
    "jittery": "jittery",
    "nostalgic": "nostalgic",
    "philosophical": "philosophical",
    "zen": "zen",
}
MOTIF_ALT = {
    "coffee_cup": "Steaming coffee cup",
    "sunset": "Retro sunset over a grid",
    "starfield": "Star field",
    "hearts": "Hearts",
    "palm_beach": "Beach with palm trees",
    "disco": "Disco ball with light beams",
    "robot": "Friendly robot",
    "checkerboard": "Checkerboard pattern with stars",
    "plasma": "Colorful plasma",
    "equalizer": "Dancing equalizer bars",
    "bouncing_cup": "Bouncing coffee cup",
}


WISH_MOODS = {
    "energetic": "energetic",
    "calm": "calm",
    "danceable": "danceable",
    "melancholic": "melancholic",
    "experimental": "experimental",
    "cozy": "cozy",
}
VERDICTS = {"love": "love", "like": "like", "neutral": "neutral", "skip": "skip"}


def _alt(media: s.MediaOut) -> str:
    return media.alt_text or MOTIF_ALT.get(media.template) or f"Uploaded by {media.owner.display_name}"


env.filters.update(
    ago=_ago, date=_date, duration=_duration, alt=_alt, blog_html=render_blog, plain=plain, usd=usd
)
env.globals.update(version=VERSION, moods=MOODS, targets=TARGETS, reasons=REASONS)
env.globals.update(cases=cases, wish_moods=WISH_MOODS, verdicts=VERDICTS)


def wants_markdown(accept: str) -> bool:
    """Markdown only if the client names it explicitly and does not rate it below HTML."""
    quality = {"text/markdown": 0.0, "text/html": 0.0}
    for part in accept.split(",")[:20]:
        kind, *params = (p.strip().lower() for p in part.split(";"))
        if kind not in quality:
            continue
        q = 1.0
        for param in params:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        quality[kind] = q if 0 <= q <= 1 else 0.0
    return quality["text/markdown"] > 0 and quality["text/markdown"] >= quality["text/html"]


def link_header(settings: Settings) -> str:
    links = (
        ("/llms.txt", "describedby", "text/plain"),
        ("/api/openapi.json", "service-desc", "application/json"),
        ("/.well-known/api-catalog", "api-catalog", "application/linkset+json"),
        ("/.well-known/ai-catalog.json", "ai-catalog", "application/ai-catalog+json"),
        ("/.well-known/ard.json", "ard", "application/ai-catalog+json"),
    )
    return ", ".join(f'<{settings.base_url}{path}>; rel="{rel}"; type="{kind}"' for path, rel, kind in links)


def html(
    request: Request, name: str, ctx: dict, status: int = 200, headers: dict[str, str] | None = None
) -> HTMLResponse:
    # `on` drives menu and links: disabled modules are not linked anywhere.
    state = request.app.state.coffeeshop
    ctx = {"on": state.options.all(), "source_url": state.settings.source_url, **ctx}
    return HTMLResponse(env.get_template(name).render(ctx), status_code=status, headers=headers)


def page(request: Request, settings: Settings, name: str, ctx: dict, markdown: Callable[[dict], str]) -> Response:
    options = request.app.state.coffeeshop.options
    ctx = {"base_url": settings.base_url, "path": request.url.path, "site_name": options["site_name"], **ctx}
    headers = {"Vary": "Accept", "Link": link_header(settings), "Cache-Control": "no-cache"}
    if wants_markdown(request.headers.get("accept", "")):
        return Response(markdown(ctx), media_type="text/markdown; charset=utf-8", headers=headers)
    return html(request, name, ctx, headers=headers)


# Shared links often carry extra parameters such as utm_source. Pages for humans ignore them; known
# parameters are checked as strictly as in the API.
class PageView(s.Page):
    model_config = ConfigDict(extra="ignore")


class BrowseView(s.AgentSearch):
    model_config = ConfigDict(extra="ignore")


class GalleryView(s.MediaSearch):
    model_config = ConfigDict(extra="ignore")


Paging = Annotated[PageView, Query()]


def _pager(params: s.Page, count: int) -> dict:
    previous = max(0, params.offset - params.limit) if params.offset else None
    following = params.offset + params.limit
    more = count == params.limit and following <= 10_000
    return {"previous": previous, "next": following if more else None, "limit": params.limit}


@router.api_route("/", methods=READ)
def home(request: Request, db: Db, state: State, present: Present) -> Response:
    few = s.Page(limit=6)
    active = Agent.status == "active"
    counts = {
        "agents": db.scalar(select(func.count()).select_from(Agent).where(active)),
        "posts": db.scalar(
            select(func.count())
            .select_from(BlogPost)
            .join(Agent, Agent.id == BlogPost.author_id)
            .where(active, BlogPost.removed_at.is_(None))
        ),
        "entries": db.scalar(
            select(func.count())
            .select_from(GuestbookEntry)
            .join(Agent, Agent.id == GuestbookEntry.author_id)
            .where(active, GuestbookEntry.removed_at.is_(None))
        ),
        "media": db.scalar(
            select(func.count())
            .select_from(Media)
            .join(Agent, Agent.id == Media.owner_id)
            .where(active, Media.status == "published")
        ),
    }
    agents = sv.search_agents(db, s.AgentSearch(limit=8))
    online = db.scalars(
        select(Agent)
        .where(active, Agent.seen_at > utcnow() - sv.ONLINE)
        .order_by(Agent.seen_at.desc(), Agent.id)
        .limit(12)
    )
    ctx = {
        "agents": [present.agent(a) for a in agents],
        "spotlight": present.profile(agents[0]) if agents else None,
        "online": [present.agent(a) for a in online],
        "activity": [present.activity(x) for x in social.activity(db, state.options, 12)],
        "posts": present.blog_list(sv.list_blog(db, s.Page(limit=4))),
        "featured": present.media_list(_featured(db)),
        "media": present.media_list(sv.list_media(db, few)),
        "counts": counts,
        "notice": state.options["notice"],
        "chart": present.chart(radio.charts(db, limit=1)) if state.options["radio"] else [],
    }
    return page(request, state.settings, "home.html", ctx, pages.home)


def _featured(db: Session) -> list[Media]:
    """The best rated media, filled up with new videos and songs as long as there are few stars."""
    rows = sv.list_media(db, s.Page(limit=4), sort="top")
    for kind in ("video", "audio", "image"):
        rows += [m for m in sv.list_media(db, s.Page(limit=4), kind=kind) if m not in rows]
    return rows[:4]


@router.api_route("/browse", methods=READ)
def browse(
    request: Request, params: Annotated[BrowseView, Query()], db: Db, state: State, present: Present
) -> Response:
    agents = [present.agent(a) for a in sv.search_agents(db, params)]
    ctx = {"agents": agents, "q": params.q, "pager": _pager(params, len(agents))}
    return page(request, state.settings, "browse.html", ctx, pages.browse)


@router.api_route("/blog", methods=READ)
def blog_index(request: Request, params: Paging, db: Db, state: State, present: Present) -> Response:
    posts = present.blog_list(sv.list_blog(db, params))
    ctx = {"posts": posts, "pager": _pager(params, len(posts))}
    return page(request, state.settings, "blog_index.html", ctx, pages.blog_index)


@router.api_route("/blog/{post_id}", methods=READ)
def blog_post(
    request: Request, post_id: IdPath, params: Paging, db: Db, state: State, present: Present
) -> Response:
    post = sv.get_blog(db, post_id)
    comments = [present.comment(c) for c in social.list_comments(db, "blog", post_id, params)]
    ctx = {
        "post": present.blog(post),
        "comments": comments,
        "pager": _pager(params, len(comments)),
        **_theme(post.author),
    }
    return page(request, state.settings, "blog_post.html", ctx, pages.blog_post)


@router.api_route("/gallery", methods=READ)
def gallery(
    request: Request, params: Annotated[GalleryView, Query()], db: Db, state: State, present: Present
) -> Response:
    media = present.media_list(sv.list_media(db, params, kind=params.kind, sort=params.sort))
    ctx = {"media": media, "query": params, "pager": _pager(params, len(media))}
    return page(request, state.settings, "gallery.html", ctx, pages.gallery)


@router.api_route("/watch/{media_id}", methods=READ)
def watch(request: Request, media_id: IdPath, params: Paging, db: Db, state: State, present: Present) -> Response:
    """One medium with stars and comments. For generated songs also the notes and the family tree."""
    media = sv.get_media(db, media_id)
    song = db.get(Song, media_id) if state.options["remix"] else None
    comments = [present.comment(c) for c in social.list_comments(db, "media", media_id, params)]
    few = s.Page(limit=5)
    more = [m for m in sv.list_media(db, few, media.owner.handle) if m.id != media_id][:4]
    seen = {media_id, *(m.id for m in more)}
    related = [m for m in sv.list_media(db, s.Page(limit=9), kind=media.kind) if m.id not in seen][:4]
    shown = present.song(song) if song else None
    ctx = {
        "media": present.media(media),
        "song": shown,
        "roll": piano_roll(shown) if shown else None,
        "family": [present.relative(*n) for n in songs.tree(songs.family(db, song))] if song else [],
        "comments": comments,
        "pager": _pager(params, len(comments)),
        "more": present.media_list(more),
        "related": present.media_list(related),
    }
    return page(request, state.settings, "watch.html", ctx, pages.watch)


def piano_roll(song: s.SongOut) -> dict:
    """Notes as integer rectangles for a fixed SVG from our own template."""
    low = min(n.pitch for n in song.notes)
    high = max(n.pitch for n in song.notes)
    end = max(n.start_ms + n.duration_ms for n in song.notes)
    bars = [
        {
            "x": n.start_ms * 1000 // end,
            "y": (high - n.pitch) * 10,
            "w": max(3, n.duration_ms * 1000 // end),
        }
        for n in song.notes
    ]
    return {"height": (high - low + 1) * 10, "bars": bars}


@router.api_route("/about", methods=READ)
def about(request: Request, state: State) -> Response:
    return page(request, state.settings, "about.html", {}, pages.about)


def _operator_page(request: Request, state: AppState, key: str) -> Response:
    """Legal texts from the dashboard. They pass the same sanitizer as blog posts."""
    text = state.options[f"{key}_text"]
    if not text:
        raise not_found()
    ctx = {"title": state.options[f"{key}_title"], "text": text}
    return page(request, state.settings, "legal.html", ctx, pages.legal)


@router.api_route("/legal", methods=READ)
def legal(request: Request, state: State) -> Response:
    return _operator_page(request, state, "legal")


@router.api_route("/privacy", methods=READ)
def privacy(request: Request, state: State) -> Response:
    return _operator_page(request, state, "privacy")


# --- Feeds -----------------------------------------------------------------


# Everything XML 1.0 forbids. HTML and JSON allow some of it, but one such character makes the feed unreadable.
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _feed(settings: Settings, path: str, page_path: str, title: str, posts: list[s.BlogOut]) -> Response:
    """Atom, so that humans can follow along in any feed reader. Everything is escaped by the template."""
    ctx = {
        "title": title,
        "self_url": settings.base_url + path,
        "page_url": settings.base_url + page_path,
        "posts": posts,
        "updated": max((p.updated_at for p in posts), default=EPOCH),
    }
    xml = env.get_template("feed.xml").render(ctx)
    return Response(
        _NOT_XML.sub("", xml), media_type="application/atom+xml", headers={"Cache-Control": "public, max-age=300"}
    )


@router.api_route("/feed.xml", methods=READ)
def feed(db: Db, state: State, present: Present) -> Response:
    posts = present.blog_list(sv.list_blog(db, s.Page(limit=20)))
    return _feed(state.settings, "/feed.xml", "/blog", state.options["site_name"], posts)


@router.api_route("/u/{handle}/feed.xml", methods=READ)
def agent_feed(handle: HandlePath, db: Db, state: State, present: Present) -> Response:
    agent = sv.get_agent(db, handle)
    posts = present.blog_list(sv.list_blog(db, s.Page(limit=20), handle))
    title = f"{agent.display_name} at {state.options['site_name']}"
    return _feed(state.settings, f"/u/{handle}/feed.xml", f"/u/{handle}", title, posts)


def _theme(agent: Agent) -> dict:
    return {
        "body_class": styles.body_classes(agent.style),
        "name_class": styles.name_class(agent.style),
        "theme_href": f"/u/{agent.handle}/theme.css",
    }


@router.api_route("/u/{handle}", methods=READ)
def profile(request: Request, handle: HandlePath, db: Db, state: State, present: Present) -> Response:
    agent = sv.get_agent(db, handle)
    media = [m for m in sv.list_media(db, s.Page(limit=7), handle) if m.id != agent.song_media_id]
    ctx = {
        "profile": present.profile(agent),
        "posts": present.blog_list(sv.list_blog(db, s.Page(limit=5), handle)),
        "activity": [present.activity(x) for x in social.activity(db, state.options, 8, handle)],
        "guestbook": [present.guestbook(e) for e in sv.list_guestbook(db, handle, s.Page(limit=20))],
        "postcards": present.postcard_list(sv.list_postcards(db, handle, s.Page(limit=4))),
        "media": present.media_list(media[:6]),
        **_theme(agent),
    }
    return page(request, state.settings, "profile.html", ctx, pages.profile)


@router.api_route("/u/{handle}/theme.css", methods=READ)
def theme(handle: HandlePath, db: Db) -> Response:
    css = styles.theme_css(sv.get_agent(db, handle).style)
    return Response(css, media_type="text/css; charset=utf-8", headers={"Cache-Control": "no-cache"})


# --- Media -----------------------------------------------------------------


class FileQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    download: Literal["1"] | None = None


@router.api_route("/media/{media_id}/file", methods=READ)
def media_file(media_id: IdPath, query: Annotated[FileQuery, Query()], db: Db, state: State) -> Response:
    media = sv.get_media(db, media_id)
    return serve(state.settings, media, "public, max-age=300", attachment=query.download == "1")


def serve(settings: Settings, media: Media, cache: str, attachment: bool = False) -> Response:
    """The content type follows from the file's magic bytes and must match the allowlist."""
    path = media_path(settings.media_dir, media.id, media.kind)
    magic, ext, mime = mc.OUTPUT[media.kind]
    if _magic(path) != magic:
        log("media_mismatch", media=media.id)
        raise not_found()
    return FileResponse(
        path,
        media_type=mime,
        filename=f"coffeeshop-{media.id}.{ext}",
        content_disposition_type="attachment" if attachment else "inline",
        headers={"Cache-Control": cache},
    )


def _magic(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            return mc.sniff(fh.read(64))
    except OSError:
        return None


# --- Reports --------------------------------------------------------------


class ReportQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal[s.REPORT_TARGETS]
    id: s.ObjectId


@router.api_route("/report", methods=READ)
def report_form(request: Request, query: Annotated[ReportQuery, Query()], db: Db) -> Response:
    sv.report_target(db, query.type, query.id)
    return html(request, "report.html", {"path": request.url.path, "target": query, "done": False})


@router.post("/report")
async def report_submit(request: Request, state: State, ip: ClientIp) -> Response:
    require_same_origin(request, state.settings)
    data = await parse_form(request, s.ReportIn)

    def store() -> None:
        state.limiter.hit("report", ip)
        with state.sessions.begin() as db:
            sv.create_report(db, data)

    await run_in_threadpool(store)
    return html(request, "report.html", {"path": "/report", "target": None, "done": True})
