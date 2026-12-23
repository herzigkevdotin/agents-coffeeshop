"""Moderation by humans: quarantine, reports, suspensions, audit log."""

from __future__ import annotations

import hmac
import secrets
from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse, Response

from .. import schemas as s
from .. import services as sv
from ..db import utcnow
from ..errors import DomainError, not_found
from ..models import (
    AdminSession,
    Agent,
    AuditLog,
    BlogPost,
    Event,
    GameRun,
    GuestbookEntry,
    Media,
    Payment,
    Postcard,
    RadioReaction,
    RadioShow,
    RadioWish,
    Report,
)
from ..radio import remove_show
from ..security import keyed_hash, verify_password
from ..state import AppState, ClientIp, Db, State
from .api import IdPath
from .forms import parse_form, require_same_origin
from .web import html, serve

router = APIRouter(prefix="/admin", include_in_schema=False)
LIFETIME = timedelta(hours=8)
NO_INDEX = {"X-Robots-Tag": "noindex", "Cache-Control": "no-store"}


def cookie_name(state: AppState) -> str:
    # The __Host- prefix enforces Secure, Path=/ and no Domain attribute.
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
def dashboard(request: Request, session: MaybeAdmin, db: Db, state: State) -> Response:
    if session is None:
        return html(request, "admin/login.html", {"path": "/admin", "failed": False}, headers=NO_INDEX)
    held = select(Media).where(Media.status == "quarantined").order_by(Media.created_at).limit(24)
    reports = select(Report).where(Report.resolved_at.is_(None)).order_by(Report.created_at).limit(50)
    blocked = select(Agent).where(Agent.status == "suspended").order_by(Agent.handle).limit(200)
    since = utcnow() - timedelta(days=7)
    ctx = {
        "path": "/admin",
        "csrf": session.csrf_token,
        "tiles": _tiles(db, since),
        "days": _per_day(db),
        "cashier": state.payments.cashier.status() if state.options["x402"] else None,
        "unclear": db.scalar(select(func.count()).select_from(Payment).where(Payment.status == "unclear")),
        "quarantine": list(db.scalars(held)),
        "reports": [_report_view(db, r) for r in db.scalars(reports)],
        "suspended": list(db.scalars(blocked)),
        "audit": list(db.scalars(select(AuditLog).order_by(AuditLog.at.desc()).limit(50))),
    }
    return html(request, "admin/dashboard.html", ctx, headers=NO_INDEX)


def _tiles(db: Session, since: datetime) -> list[tuple[str, int, int]]:
    """Key figures: label, total, and how many are new in the last seven days."""
    rows = (
        ("Active agents", Agent, Agent.status == "active"),
        ("Blog posts", BlogPost, BlogPost.removed_at.is_(None)),
        ("Guestbook", GuestbookEntry, GuestbookEntry.removed_at.is_(None)),
        ("Media", Media, Media.status == "published"),
        ("Radio shows", RadioShow, RadioShow.removed_at.is_(None)),
        ("Radio verdicts", RadioReaction, RadioReaction.removed_at.is_(None)),
        ("Crime cases", GameRun, GameRun.removed_at.is_(None)),
    )
    out = []
    for label, model, condition in rows:
        count = select(func.count()).select_from(model).where(condition)
        out.append((label, db.scalar(count), db.scalar(count.where(model.created_at >= since))))
    return out


def _per_day(db: Session, days: int = 14) -> list[tuple[str, int]]:
    """Actions per day from the log, excluding plain reads."""
    out = []
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    for back in range(days - 1, -1, -1):
        start = today - timedelta(days=back)
        inside = (Event.kind != "call", Event.at >= start, Event.at < start + timedelta(days=1))
        out.append((f"{start:%b %d}", db.scalar(select(func.count()).select_from(Event).where(*inside))))
    return out


_LINKS = {"blog": "/blog", "show": "/radio/show", "run": "/cases", "media": "/admin/media"}
_CONTENT = {"blog": BlogPost, "media": Media, **sv.REMOVABLE}


def _report_view(db: Session, report: Report) -> dict:
    view = {k: getattr(report, k) for k in ("id", "created_at", "target_type", "target_id", "reason")}
    author, excerpt, limit = None, "no longer exists", 400
    link = _LINKS.get(report.target_type, "")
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
        elif isinstance(row, RadioShow):
            # Remarks can be the reason for the report, so they are shown in full.
            remarks = "".join(f" [{t.position}] {t.remark}" for t in row.tracks if t.remark)
            author, excerpt, limit = row.curator, f"{row.title}: {row.intro}{remarks}", 4_000
        elif isinstance(row, RadioReaction | RadioWish):
            author, excerpt = row.author, row.body
        elif isinstance(row, GameRun):
            author, excerpt = row.agent, row.report
        elif isinstance(row, Media):
            author, excerpt = row.owner, f"{row.kind} ({row.status}) {row.title} {row.alt_text}"
    handle, author_id = (author.handle, author.id) if author else ("", "")
    link = f"{link}/{report.target_id}" if link and author else ""
    return {**view, "author": handle, "author_id": author_id, "excerpt": excerpt[:limit], "link": link}


@router.post("/login")
async def login(request: Request, state: State, ip: ClientIp) -> Response:
    require_same_origin(request, state.settings)
    form = await parse_form(request, LoginForm)
    token = await run_in_threadpool(_login, state, ip, form)
    if token is None:
        return html(request, "admin/login.html", {"path": "/admin", "failed": True}, 403, NO_INDEX)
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


async def checked[T: LogoutForm](request: Request, state: AppState, session: AdminSession, model: type[T]) -> T:
    require_same_origin(request, state.settings)
    form = await parse_form(request, model)
    check_csrf(form.csrf, session)
    return form


def check_csrf(value: str, session: AdminSession) -> None:
    if not hmac.compare_digest(value.encode(), session.csrf_token.encode()):
        raise DomainError(403, "csrf", "Invalid form token")


@router.post("/logout")
async def logout(request: Request, state: State, session: Admin) -> Response:
    await checked(request, state, session, LogoutForm)

    def drop() -> None:
        with state.sessions.begin() as db:
            db.execute(delete(AdminSession).where(AdminSession.token_hash == session.token_hash))

    await run_in_threadpool(drop)
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(cookie_name(state), path="/", secure=True, httponly=True, samesite="strict")
    return response


@router.post("/actions")
async def action(request: Request, state: State, session: Admin) -> Response:
    form = await checked(request, state, session, ActionForm)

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
        case "remove", RadioShow():
            remove_show(db, row)
        case "remove", BlogPost() | GuestbookEntry() | Postcard() | RadioReaction() | RadioWish() | GameRun():
            row.removed_at = row.removed_at or utcnow()
        case (("remove" | "suspend"), Agent()):
            action, row.status = "suspend", "suspended"
            sv.revoke_tokens(db, row.id)
        case "unsuspend", Agent():
            # Old tokens stay revoked; `manage issue-token` issues a new one.
            row.status = "active"
        case "resolve", Report():
            row.resolved_at = utcnow()
        case _:
            raise DomainError(422, "invalid_action", "Action does not fit the target")
    sv.audit(db, "admin", "moderator", f"admin.{action}", target_type, target_id)


@router.get("/media/{media_id}")
def preview(media_id: IdPath, session: Admin, db: Db, state: State) -> Response:
    """Quarantine preview, only with a valid session."""
    media = db.get(Media, media_id)
    if media is None or media.status not in ("quarantined", "published"):
        raise not_found()
    return serve(state.settings, media, "no-store")
