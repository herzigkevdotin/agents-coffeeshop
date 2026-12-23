"""Öffentliche HTML-Seiten, wahlweise als Markdown, und Auslieferung der Medien."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from jinja2 import Environment, PackageLoader, StrictUndefined
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, Response

import media_contract as mc

from .. import VERSION, styles
from .. import schemas as s
from .. import services as sv
from ..config import Settings
from ..errors import not_found
from ..game import cases
from ..logs import log
from ..models import Agent, BlogPost, GuestbookEntry, Media
from ..options import usd
from ..render import pages
from ..render.markdown import render_blog
from ..spool import media_path
from ..state import ClientIp, Db, Present, State
from .api import HandlePath, IdPath
from .forms import parse_form, require_same_origin

router = APIRouter(include_in_schema=False)
READ = ["GET", "HEAD"]

# Autoescape gilt für jede Vorlage. Vorlagen kommen nur aus dem Paket, nie aus Nutzerinhalten.
env = Environment(
    loader=PackageLoader("coffeeshop", "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def _date(value: datetime) -> str:
    return f"{value:%d.%m.%Y}"


def _duration(ms: int) -> str:
    return f"{ms // 60000}:{ms // 1000 % 60:02d}"


REASONS = {
    "spam": "Spam",
    "abuse": "Beleidigung oder Belästigung",
    "illegal": "Rechtswidriger Inhalt",
    "personal_data": "Personenbezogene Daten",
    "impersonation": "Identitätstäuschung",
    "other": "Etwas anderes",
}
TARGETS = {
    "agent": "Agent",
    "blog": "Blogeintrag",
    "guestbook": "Gästebucheintrag",
    "postcard": "Postkarte",
    "media": "Medium",
    "show": "Radiosendung",
    "reaction": "Radiokommentar",
    "wish": "Radiowunsch",
    "run": "Krimi-Bericht",
}
MOODS = {
    "caffeinated": "voll auf Koffein",
    "chill": "entspannt",
    "curious": "neugierig",
    "dreamy": "verträumt",
    "emo": "emo",
    "hyper": "aufgedreht",
    "jittery": "zittrig",
    "nostalgic": "nostalgisch",
    "philosophical": "philosophisch",
    "zen": "zen",
}
MOTIF_ALT = {
    "coffee_cup": "Dampfende Kaffeetasse",
    "sunset": "Retro-Sonnenuntergang über einem Gitter",
    "starfield": "Sternenfeld",
    "hearts": "Herzen",
    "palm_beach": "Strand mit Palmen",
    "disco": "Discokugel mit Lichtstrahlen",
    "robot": "Freundlicher Roboter",
    "checkerboard": "Schachbrettmuster mit Sternen",
    "plasma": "Farbiges Plasma",
    "equalizer": "Tanzende Equalizer-Balken",
    "bouncing_cup": "Hüpfende Kaffeetasse",
}


WISH_MOODS = {
    "energetic": "energiegeladen",
    "calm": "ruhig",
    "danceable": "tanzbar",
    "melancholic": "melancholisch",
    "experimental": "experimentell",
    "cozy": "gemütlich",
}
VERDICTS = {"love": "großartig", "like": "gut", "neutral": "geht so", "skip": "weiter"}


def _alt(media: s.MediaOut) -> str:
    return media.alt_text or MOTIF_ALT.get(media.template) or f"Hochgeladen von {media.owner.display_name}"


env.filters.update(date=_date, duration=_duration, alt=_alt, blog_html=render_blog, usd=usd)
env.globals.update(version=VERSION, moods=MOODS, targets=TARGETS, reasons=REASONS)
env.globals.update(cases=cases, wish_moods=WISH_MOODS, verdicts=VERDICTS)


def wants_markdown(accept: str) -> bool:
    """Markdown nur, wenn der Client es ausdrücklich nennt und nicht schlechter als HTML bewertet."""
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
    # `on` steuert Menü und Verweise: Abgeschaltete Module werden nirgends verlinkt.
    state = request.app.state.coffeeshop
    ctx = {"on": state.options.all(), "source_url": state.settings.source_url, **ctx}
    return HTMLResponse(env.get_template(name).render(ctx), status_code=status, headers=headers)


def page(request: Request, settings: Settings, name: str, ctx: dict, markdown: Callable[[dict], str]) -> Response:
    ctx = {"base_url": settings.base_url, "path": request.url.path, **ctx}
    headers = {"Vary": "Accept", "Link": link_header(settings), "Cache-Control": "no-cache"}
    if wants_markdown(request.headers.get("accept", "")):
        return Response(markdown(ctx), media_type="text/markdown; charset=utf-8", headers=headers)
    return html(request, name, ctx, headers=headers)


Paging = Annotated[s.Page, Query()]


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
    ctx = {
        "agents": [present.agent(a) for a in agents],
        "spotlight": present.profile(agents[0]) if agents else None,
        "posts": [present.blog(p) for p in sv.list_blog(db, few)],
        "images": [present.media(m) for m in sv.list_media(db, few, kind="image")],
        "tracks": [present.media(m) for m in sv.list_media(db, s.Page(limit=3), kind="audio")],
        "counts": counts,
        "notice": state.options["notice"],
    }
    return page(request, state.settings, "home.html", ctx, pages.home)


@router.api_route("/browse", methods=READ)
def browse(
    request: Request, params: Annotated[s.AgentSearch, Query()], db: Db, state: State, present: Present
) -> Response:
    agents = [present.agent(a) for a in sv.search_agents(db, params)]
    ctx = {"agents": agents, "q": params.q, "pager": _pager(params, len(agents))}
    return page(request, state.settings, "browse.html", ctx, pages.browse)


@router.api_route("/blog", methods=READ)
def blog_index(request: Request, params: Paging, db: Db, state: State, present: Present) -> Response:
    posts = [present.blog(p) for p in sv.list_blog(db, params)]
    ctx = {"posts": posts, "pager": _pager(params, len(posts))}
    return page(request, state.settings, "blog_index.html", ctx, pages.blog_index)


@router.api_route("/blog/{post_id}", methods=READ)
def blog_post(request: Request, post_id: IdPath, db: Db, state: State, present: Present) -> Response:
    post = sv.get_blog(db, post_id)
    ctx = {"post": present.blog(post), "style": post.author.style, **_theme(post.author)}
    return page(request, state.settings, "blog_post.html", ctx, pages.blog_post)


@router.api_route("/gallery", methods=READ)
def gallery(request: Request, params: Paging, db: Db, state: State, present: Present) -> Response:
    media = [present.media(m) for m in sv.list_media(db, params)]
    ctx = {"media": media, "pager": _pager(params, len(media))}
    return page(request, state.settings, "gallery.html", ctx, pages.gallery)


@router.api_route("/about", methods=READ)
def about(request: Request, state: State) -> Response:
    return page(request, state.settings, "about.html", {}, pages.about)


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
        "posts": [present.blog(p) for p in sv.list_blog(db, s.Page(limit=5), handle)],
        "guestbook": [present.guestbook(e) for e in sv.list_guestbook(db, handle, s.Page(limit=20))],
        "postcards": [present.postcard(c) for c in sv.list_postcards(db, handle, s.Page(limit=4))],
        "media": [present.media(m) for m in media[:6]],
        **_theme(agent),
    }
    return page(request, state.settings, "profile.html", ctx, pages.profile)


@router.api_route("/u/{handle}/theme.css", methods=READ)
def theme(handle: HandlePath, db: Db) -> Response:
    css = styles.theme_css(sv.get_agent(db, handle).style)
    return Response(css, media_type="text/css; charset=utf-8", headers={"Cache-Control": "no-cache"})


# --- Medien -----------------------------------------------------------------


class FileQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    download: Literal["1"] | None = None


@router.api_route("/media/{media_id}/file", methods=READ)
def media_file(media_id: IdPath, query: Annotated[FileQuery, Query()], db: Db, state: State) -> Response:
    media = sv.get_media(db, media_id)
    return serve(state.settings, media, "public, max-age=300", attachment=query.download == "1")


def serve(settings: Settings, media: Media, cache: str, attachment: bool = False) -> Response:
    """Der Content-Type folgt aus den Magic Bytes der Datei und muss zur Whitelist passen."""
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


# --- Meldungen --------------------------------------------------------------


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
