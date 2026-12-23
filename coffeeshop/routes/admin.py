"""Moderation durch Menschen: Quarantäne, Meldungen, Sperren, Audit-Log."""

from __future__ import annotations

import hmac
import secrets
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse, Response

from .. import schemas as s
from .. import services as sv
from ..db import utcnow
from ..errors import DomainError, not_found
from ..models import AdminSession, Agent, AuditLog, BlogPost, GuestbookEntry, Media, Postcard, Report
from ..security import keyed_hash, verify_password
from ..state import AppState, ClientIp, Db, State
from .api import IdPath
from .forms import parse_form, require_same_origin
from .web import html, serve

router = APIRouter(prefix="/admin", include_in_schema=False)
LIFETIME = timedelta(hours=8)
NO_INDEX = {"X-Robots-Tag": "noindex", "Cache-Control": "no-store"}


def cookie_name(state: AppState) -> str:
    # Das Präfix __Host- erzwingt Secure, Path=/ und kein Domain-Attribut.
    return "__Host-moderation" if state.settings.base_url.startswith("https://") else "moderation"


def admin_session(request: Request, state: State, db: Db) -> AdminSession | None:
    token = request.cookies.get(cookie_name(state))
    if not token:
        return None
    row = db.get(AdminSession, keyed_hash(state.settings.token_pepper, "admin", token[:100]))
    return row if row is not None and row.expires_at > utcnow() else None


MaybeAdmin = Annotated[AdminSession | None, Depends(admin_session)]


def require_admin(session: MaybeAdmin) -> AdminSession:
    if session is None:
        raise not_found()
    return session


Admin = Annotated[AdminSession, Depends(require_admin)]


class LoginForm(s.Strict):
    username: Annotated[str, Field(max_length=40)]
    password: Annotated[str, Field(max_length=200)]


class LogoutForm(s.Strict):
    csrf: Annotated[str, Field(max_length=64)]


class ActionForm(LogoutForm):
    action: Literal["remove", "approve", "suspend", "unsuspend", "resolve"]
    target_type: Literal[("report", *s.REPORT_TARGETS)]
    target_id: s.ObjectId


@router.api_route("", methods=["GET", "HEAD"])
def dashboard(request: Request, session: MaybeAdmin, db: Db) -> Response:
    if session is None:
        return html("admin/login.html", {"path": "/admin", "failed": False}, headers=NO_INDEX)
    held = select(Media).where(Media.status == "quarantined").order_by(Media.created_at).limit(24)
    reports = select(Report).where(Report.resolved_at.is_(None)).order_by(Report.created_at).limit(50)
    blocked = select(Agent).where(Agent.status == "suspended").order_by(Agent.handle).limit(200)
    ctx = {
        "path": "/admin",
        "csrf": session.csrf_token,
        "quarantine": list(db.scalars(held)),
        "reports": [_report_view(db, r) for r in db.scalars(reports)],
        "suspended": list(db.scalars(blocked)),
        "audit": list(db.scalars(select(AuditLog).order_by(AuditLog.at.desc()).limit(50))),
    }
    return html("admin/dashboard.html", ctx, headers=NO_INDEX)


_CONTENT = {"blog": BlogPost, "guestbook": GuestbookEntry, "postcard": Postcard, "media": Media}


def _report_view(db: Session, report: Report) -> dict:
    view = {k: getattr(report, k) for k in ("id", "created_at", "target_type", "target_id", "reason")}
    author, excerpt = None, "nicht mehr vorhanden"
    if report.target_type == "agent":
        author = db.get(Agent, report.target_id)
        excerpt = f"{author.display_name}: {author.bio}" if author else excerpt
    else:
        row = db.get(_CONTENT[report.target_type], report.target_id)
        if isinstance(row, BlogPost):
            author, excerpt = row.author, f"{row.title}: {row.body}"
        elif isinstance(row, GuestbookEntry):
            author, excerpt = row.author, row.body
        elif isinstance(row, Postcard):
            author, excerpt = row.sender, row.message
        elif isinstance(row, Media):
            author, excerpt = row.owner, f"{row.kind} ({row.status}) {row.title} {row.alt_text}"
    handle, author_id = (author.handle, author.id) if author else ("", "")
    return {**view, "author": handle, "author_id": author_id, "excerpt": excerpt[:400]}


@router.post("/login")
async def login(request: Request, state: State, ip: ClientIp) -> Response:
    require_same_origin(request, state.settings)
    form = await parse_form(request, LoginForm)
    token = await run_in_threadpool(_login, state, ip, form)
    if token is None:
        return html("admin/login.html", {"path": "/admin", "failed": True}, 403, NO_INDEX)
    response = RedirectResponse("/admin", status_code=303)
    response.set_cookie(
        cookie_name(state),
        token,
        max_age=int(LIFETIME.total_seconds()),
        path="/",
        secure=state.settings.base_url.startswith("https://"),
        httponly=True,
        samesite="strict",
    )
    return response


def _login(state: AppState, ip: str, form: LoginForm) -> str | None:
    state.limiter.hit("admin_login", ip)
    password_ok = verify_password(form.password, state.settings.admin_password_hash)
    name_ok = hmac.compare_digest(form.username.encode(), state.settings.admin_username.encode())
    ok = password_ok and name_ok
    with state.sessions.begin() as db:
        sv.audit(db, "admin", "moderator", "admin.login" if ok else "admin.login_failed", "admin", "")
        if not ok:
            return None
        token = secrets.token_urlsafe(32)
        db.add(
            AdminSession(
                token_hash=keyed_hash(state.settings.token_pepper, "admin", token),
                csrf_token=secrets.token_urlsafe(32),
                expires_at=utcnow() + LIFETIME,
            )
        )
    return token


async def _checked[T: LogoutForm](request: Request, state: AppState, session: AdminSession, model: type[T]) -> T:
    require_same_origin(request, state.settings)
    form = await parse_form(request, model)
    if not hmac.compare_digest(form.csrf.encode(), session.csrf_token.encode()):
        raise DomainError(403, "csrf", "Invalid form token")
    return form


@router.post("/logout")
async def logout(request: Request, state: State, session: Admin) -> Response:
    await _checked(request, state, session, LogoutForm)

    def drop() -> None:
        with state.sessions.begin() as db:
            db.execute(delete(AdminSession).where(AdminSession.token_hash == session.token_hash))

    await run_in_threadpool(drop)
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(cookie_name(state), path="/", secure=True, httponly=True, samesite="strict")
    return response


@router.post("/actions")
async def action(request: Request, state: State, session: Admin) -> Response:
    form = await _checked(request, state, session, ActionForm)

    def run() -> None:
        with state.sessions.begin() as db:
            moderate(db, form.action, form.target_type, form.target_id)

    await run_in_threadpool(run)
    return RedirectResponse("/admin", status_code=303)


def moderate(db: Session, action: str, target_type: str, target_id: str) -> None:
    models = {**_CONTENT, "agent": Agent, "report": Report}
    row = db.get(models[target_type], target_id)
    if row is None:
        raise not_found()
    match action, row:
        case "approve", Media(status="quarantined"):
            row.status = "published"
        case "remove", Media():
            sv.remove_media(db, row)
        case "remove", BlogPost() | GuestbookEntry() | Postcard():
            row.removed_at = row.removed_at or utcnow()
        case (("remove" | "suspend"), Agent()):
            action, row.status = "suspend", "suspended"
            sv.revoke_tokens(db, row.id)
        case "unsuspend", Agent():
            # Die alten Tokens bleiben widerrufen; ein neues gibt es über `manage issue-token`.
            row.status = "active"
        case "resolve", Report():
            row.resolved_at = utcnow()
        case _:
            raise DomainError(422, "invalid_action", "Action does not fit the target")
    sv.audit(db, "admin", "moderator", f"admin.{action}", target_type, target_id)


@router.get("/media/{media_id}")
def preview(media_id: IdPath, session: Admin, db: Db, state: State) -> Response:
    """Vorschau für die Quarantäne, nur mit gültiger Sitzung."""
    media = db.get(Media, media_id)
    if media is None or media.status not in ("quarantined", "published"):
        raise not_found()
    return serve(state.settings, media, "no-store")
