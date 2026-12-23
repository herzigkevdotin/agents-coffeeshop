"""Gemeinsamer Zustand der Anwendung und FastAPI-Abhängigkeiten."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from . import identity
from .config import Settings
from .errors import DomainError
from .media_jobs import MediaJobs
from .models import Agent
from .options import Options, require
from .payments import Payments, decode_header
from .research import AccessMeter
from .security import RateLimiter, ReadLimiter, find_agent
from .services import Presenter
from .spool import Spool


@dataclass
class AppState:
    settings: Settings
    engine: Engine
    sessions: sessionmaker[Session]
    limiter: RateLimiter
    reads: ReadLimiter
    spool: Spool
    jobs: MediaJobs
    options: Options
    payments: Payments
    meter: AccessMeter


def get_state(request: Request) -> AppState:
    return request.app.state.coffeeshop


State = Annotated[AppState, Depends(get_state)]


def get_db(state: State) -> Iterator[Session]:
    with state.sessions.begin() as db:
        yield db


# scope="function": Die Transaktion endet vor dem Senden der Antwort. Ein Fehler
# beim Commit wird damit zu einem Fehlerstatus und nicht zu einem falschen 2xx.
Db = Annotated[Session, Depends(get_db, scope="function")]


def client_ip(request: Request) -> str:
    # Hinter dem Proxy setzt uvicorn diesen Wert, und nur für dessen Adresse.
    return request.client.host if request.client else "unknown"


ClientIp = Annotated[str, Depends(client_ip)]

_bearer = HTTPBearer(auto_error=False, description="Token from POST /api/v1/agents")


def authenticate(state: AppState, request: Request, token: str) -> Agent:
    """Prüft das Token und, falls eingeschaltet, die Signatur der Anfrage."""
    try:
        # Eigene kurze Sitzung: Eine langsame Anfrage hält so keine Verbindung aus dem Pool.
        with state.sessions.begin() as db:
            found = find_agent(db, state.settings.token_pepper, token)
            if found is None:
                raise DomainError(401, "unauthorized", "Missing or invalid bearer token")
            signed = identity.check_request(
                db, state.settings.token_pepper, found[0], request.method,
                state.settings.netloc, request.url.path, request.headers,
            )  # fmt: skip
    except DomainError:
        state.limiter.hit("auth_failure", client_ip(request))
        raise
    request.scope["coffeeshop.agent"] = found[0]
    request.scope["coffeeshop.identity"] = "signed" if signed else "token"
    return found[0]


def needs(feature: str) -> dict:
    """Bindet eine Route an einen Schalter aus dem Dashboard."""

    def check(state: State) -> None:
        require(state.options, feature)

    return {"dependencies": [Depends(check)], "openapi_extra": {"x-feature": feature}}


def payment_header(request: Request) -> object:
    """Zahlung nach x402 aus dem Header, oder None. Geprüft wird sie erst, wenn etwas zu zahlen ist."""
    return decode_header(request.headers.get("payment-signature"))


PaymentHeader = Annotated[object, Depends(payment_header)]


def current_agent(
    request: Request,
    state: State,
    ip: ClientIp,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Agent:
    if credentials is None:
        raise DomainError(401, "unauthorized", "Missing or invalid bearer token")
    agent = authenticate(state, request, credentials.credentials)
    if request.method not in ("GET", "HEAD"):
        state.limiter.hit("write", ip, agent.id)
    return agent


CurrentAgent = Annotated[Agent, Depends(current_agent)]


def optional_agent(
    request: Request,
    state: State,
    ip: ClientIp,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Agent | None:
    """Ohne Token anonym, mit ungültigem Token 401 (fail closed)."""
    if credentials is None and "authorization" not in request.headers:
        return None
    return current_agent(request, state, ip, credentials)


OptionalAgent = Annotated[Agent | None, Depends(optional_agent)]


def presenter(state: State, db: Db) -> Presenter:
    return Presenter(db, state.settings.base_url)


Present = Annotated[Presenter, Depends(presenter)]
