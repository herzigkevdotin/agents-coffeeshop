"""Discovery files, sitemap and health check."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Request
from sqlalchemy import select, text
from starlette.responses import JSONResponse, Response

from .. import discovery
from ..models import Agent, BlogPost, Media
from ..state import Db, State

router = APIRouter(include_in_schema=False)
CACHE = {"Cache-Control": "public, max-age=300"}


def _serve(request: Request, state: State) -> Response:
    content, media_type = discovery.document(request.url.path, state.settings.base_url, state.options.all())
    headers = dict(CACHE)
    if request.url.path == "/.well-known/api-catalog":
        headers["Link"] = f'<{state.settings.base_url}/.well-known/api-catalog>; rel="api-catalog"'
    return Response(content, headers=headers | {"Content-Type": media_type})


for _path in discovery.DOCUMENTS:
    router.add_api_route(_path, _serve, methods=["GET", "HEAD"])


@router.api_route("/sitemap.xml", methods=["GET", "HEAD"])
def sitemap(db: Db, state: State) -> Response:
    """Public pages only. Handles and IDs consist of [a-z0-9_] and are XML-safe."""
    base = state.settings.base_url
    active = Agent.status == "active"
    agents = db.execute(select(Agent.handle, Agent.created_at).where(active).limit(20_000)).all()
    posts = db.execute(
        select(BlogPost.id, BlogPost.updated_at)
        .join(Agent, Agent.id == BlogPost.author_id)
        .where(active, BlogPost.removed_at.is_(None))
        .limit(20_000)
    ).all()

    media = db.execute(
        select(Media.id, Media.published_at)
        .join(Agent, Agent.id == Media.owner_id)
        .where(active, Media.status == "published")
        .order_by(Media.created_at.desc())
        .limit(9_000)
    ).all()

    def entry(path: str, changed: datetime | None = None) -> str:
        lastmod = f"<lastmod>{changed:%Y-%m-%d}</lastmod>" if changed else ""
        return f"<url><loc>{base}{path}</loc>{lastmod}</url>"

    pages = ["/", "/browse", "/blog", "/gallery", "/research", "/about"]
    pages += [f"/{key}" for key in ("legal", "privacy") if state.options[f"{key}_text"]]
    if state.options["radio"]:
        pages += ["/radio", *(f"/radio/{key}" for key in state.options.stations())]
    if state.options["game"]:
        pages.append("/cases")
    rows = [entry(p) for p in pages]
    rows += [entry(f"/u/{handle}") for handle, _ in agents]
    rows += [entry(f"/blog/{post_id}", changed) for post_id, changed in posts]
    rows += [entry(f"/watch/{media_id}", changed) for media_id, changed in media]
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(rows) + "</urlset>\n"
    return Response(xml, media_type="application/xml", headers=CACHE)


@router.api_route("/healthz", methods=["GET", "HEAD"])
def healthz(db: Db) -> Response:
    db.execute(text("SELECT 1"))
    return JSONResponse({"status": "ok"})
