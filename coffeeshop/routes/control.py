"""Steuerung für den Betreiber: Einstellungen, Zahlungen, Radio-Auswertung, Forschungsdaten."""

from __future__ import annotations

import hmac
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Request
from pydantic import Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse, Response

from cashier.contract import MAINNET

from .. import payments, radio, research
from .. import schemas as s
from .. import services as sv
from ..models import AdminSession
from ..options import GROUPS, OPTIONS, PRODUCTS
from ..security import verify_password
from ..state import AppState, ClientIp, Db, State
from .admin import NO_INDEX, Admin, LogoutForm, check_csrf, checked
from .forms import invalid_form, read_form, require_same_origin
from .module_pages import DatasetPath, FormatPath, stream
from .web import html

router = APIRouter(prefix="/admin", include_in_schema=False)
GroupPath = Annotated[Literal[tuple(GROUPS)], Path()]
# Bei Geld genügt eine offene Sitzung nicht: Das Passwort wird noch einmal verlangt.
PASSWORD_GROUPS = {"x402"}


def _view(
    request: Request, session: AdminSession, name: str, path: str, ctx: dict, status: int = 200
) -> Response:
    return html(request, name, {"path": path, "csrf": session.csrf_token, **ctx}, status, NO_INDEX)


# --- Einstellungen ----------------------------------------------------------


@router.api_route("/settings", methods=["GET", "HEAD"])
def settings_page(request: Request, session: Admin, state: State) -> Response:
    return _settings(request, session, state)


def _settings(
    request: Request,
    session: AdminSession,
    state: AppState,
    group: str = "",
    given: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> Response:
    values = state.options.all()
    shown = {key: option.shown(values[key]) for key, option in OPTIONS.items()} | (given or {})
    ctx = {
        "groups": GROUPS,
        "options": OPTIONS,
        "products": PRODUCTS,
        "values": shown,
        "changed": {key for key in OPTIONS if state.options.changed(key)},
        "password_groups": PASSWORD_GROUPS,
        "cashier": state.payments.cashier.status(),
        "failed_group": group,
        "errors": errors or {},
        "saved": request.query_params.get("saved") if request.query_params.get("saved") in GROUPS else None,
    }
    return _view(request, session, "admin/settings.html", "/admin/settings", ctx, 422 if errors else 200)


@router.post("/settings/{group}")
async def save_settings(
    request: Request, group: GroupPath, session: Admin, state: State, ip: ClientIp
) -> Response:
    require_same_origin(request, state.settings)
    form = await read_form(request, 60)
    check_csrf(form.pop("csrf", ""), session)
    password = form.pop("password", "")
    keys = {key: option for key, option in OPTIONS.items() if option.group == group}
    if not set(form) <= set(keys):
        raise invalid_form()
    errors, changes = {}, {}
    for key, option in keys.items():
        # Ein nicht angekreuztes Kästchen schickt der Browser gar nicht mit.
        if key not in form and option.kind != "flag":
            raise invalid_form()
        try:
            changes[key] = option.parse_form(form.get(key, "0"))
        except ValueError:
            errors[key] = _hint(option)
    result = await run_in_threadpool(_save, state, ip, group, changes, errors, password)
    if result:
        given = {key: form.get(key, "0") for key in keys}
        return await run_in_threadpool(_settings, request, session, state, group, given, result)
    return RedirectResponse(f"/admin/settings?saved={group}#{group}", status_code=303)


def _hint(option) -> str:
    match option.kind:
        case "int":
            return f"Bitte eine ganze Zahl von {option.low} bis {option.high}."
        case "usd":
            return "Bitte einen Betrag von 0,001 bis 1 USD, zum Beispiel 0,05."
        case "address":
            return "Bitte eine Adresse der Form 0x mit 40 Zeichen aus 0-9 und a-f."
        case "text":
            return f"Bitte {option.low} bis {option.high} Zeichen in einer Zeile."
        case _:
            return "Dieser Wert ist nicht erlaubt."


def _save(
    state: AppState, ip: str, group: str, changes: dict[str, str], errors: dict[str, str], password: str
) -> dict[str, str]:
    if group in PASSWORD_GROUPS:
        state.limiter.hit("admin_confirm", ip)
        if not verify_password(password, state.settings.admin_password_hash):
            errors = errors | {"password": "Das Passwort stimmt nicht."}
    if group == "x402" and not errors:
        errors = _check_x402(state, changes)
    if errors:
        return errors
    with state.sessions.begin() as db:
        for key in state.options.save(db, changes):
            sv.audit(db, "admin", "moderator", "admin.setting", "setting", key, changes[key][:80])
    state.options.reload()
    return {}


def _check_x402(state: AppState, changes: dict[str, str]) -> dict[str, str]:
    """Einschalten geht nur, wenn die Kasse läuft und Netz und Adresse mitträgt."""
    if changes["x402"] == "0":
        return {}
    cashier = state.payments.cashier.status()
    if cashier is None:
        return {"x402": "Die Kasse läuft nicht. Starte sie mit dem Compose-Profil x402."}
    if not changes["x402_pay_to"]:
        return {"x402_pay_to": "Ohne Empfangsadresse kann niemand zahlen."}
    if changes["x402_network"] not in cashier.get("networks", []):
        reason = "Echtes Geld ist auf dem Server gesperrt. Dafür braucht es X402_ALLOW_MAINNET=1."
        return {
            "x402_network": reason if changes["x402_network"] == MAINNET else "Die Kasse kann dieses Netz nicht."
        }
    pinned = str(cashier.get("pinned", ""))
    if pinned and not hmac.compare_digest(pinned.lower().encode(), changes["x402_pay_to"].lower().encode()):
        return {"x402_pay_to": "Auf dem Server ist mit X402_PAY_TO eine andere Adresse fest eingestellt."}
    return {}


# --- Zahlungen --------------------------------------------------------------


@router.api_route("/payments", methods=["GET", "HEAD"])
def payments_page(request: Request, session: Admin, db: Db, state: State) -> Response:
    ctx = {
        **payments.summary(db),
        "products": PRODUCTS,
        "cashier": state.payments.cashier.status(),
        "prices": state.payments.prices(),
    }
    return _view(request, session, "admin/payments.html", "/admin/payments", ctx)


class ResolveForm(LogoutForm):
    payment_id: s.ObjectId
    paid: Annotated[str, Field(pattern="^[01]$")]


@router.post("/payments/resolve")
async def resolve_payment(request: Request, session: Admin, state: State) -> Response:
    form = await checked(request, state, session, ResolveForm)

    def run() -> None:
        with state.sessions.begin() as db:
            payments.resolve(db, form.payment_id, form.paid == "1")
            detail = "paid" if form.paid == "1" else "not_paid"
            sv.audit(db, "admin", "moderator", "admin.payment", "payment", form.payment_id, detail)

    await run_in_threadpool(run)
    return RedirectResponse("/admin/payments", status_code=303)


# --- Auswertung -------------------------------------------------------------


@router.api_route("/radio", methods=["GET", "HEAD"])
def radio_page(request: Request, session: Admin, db: Db) -> Response:
    ctx = {"insights": radio.insights(db), "moods": radio.wish_moods(db)}
    return _view(request, session, "admin/radio.html", "/admin/radio", ctx)


@router.api_route("/research", methods=["GET", "HEAD"])
def research_page(request: Request, session: Admin, db: Db, state: State) -> Response:
    state.meter.flush()
    ctx = {
        "access": research.access_summary(db),
        "events": research.event_summary(db),
        "datasets": research.DATASETS,
        "texts": state.options["research_texts"],
    }
    return _view(request, session, "admin/research.html", "/admin/research", ctx)


@router.get("/research/{name}.{fmt}")
def research_file(name: DatasetPath, fmt: FormatPath, session: Admin, db: Db, state: State) -> Response:
    if research.DATASETS[name].texts and not state.options["research_texts"]:
        raise sv.not_found()
    sv.audit(db, "admin", "moderator", "admin.export", "dataset", name, fmt)
    return stream(state, name, fmt)
