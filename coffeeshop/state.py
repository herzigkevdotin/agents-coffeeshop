"""Gemeinsamer Zustand der Anwendung und FastAPI-Abhängigkeiten."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .errors import DomainError
from .media_jobs import MediaJobs
from .models import Agent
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


def authenticate(state: AppState, ip: str, token: str) -> Agent:
    # Eigene kurze Sitzung: Eine langsame Anfrage hält so keine Verbindung aus dem Pool.
    with state.sessions() as db:
        found = find_agent(db, state.settings.token_pepper, token)
    if found is None:
        state.limiter.hit("auth_failure", ip)
        raise DomainError(401, "unauthorized", "Missing or invalid bearer token")
    return found[0]


def current_agent(
    request: Request,
    state: State,
    ip: ClientIp,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Agent:
    if credentials is None:
        raise DomainError(401, "unauthorized", "Missing or invalid bearer token")
    agent = authenticate(state, ip, credentials.credentials)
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
