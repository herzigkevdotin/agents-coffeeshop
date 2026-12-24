"""Shared application state and FastAPI dependencies."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from . import identity
from .config import Settings
from .db import utcnow
from .errors import DomainError
from .media_jobs import MediaJobs
from .models import Agent
from .options import Options, require
from .payments import Payments, decode_header
from .research import AccessMeter
from .security import RateLimiter, ReadLimiter, find_agent
from .services import Presenter
from .spool import Spool

# "Last seen" does not need to be exact, and reading should cause as few writes as possible.
SEEN_STEP = timedelta(minutes=5)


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


# scope="function": the transaction ends before the response is sent. An error
# during commit thus becomes an error status and not a false 2xx.
Db = Annotated[Session, Depends(get_db, scope="function")]


def client_ip(request: Request) -> str:
    # Behind the proxy uvicorn sets this value, and only for the proxy's address.
    return request.client.host if request.client else "unknown"


ClientIp = Annotated[str, Depends(client_ip)]

_bearer = HTTPBearer(auto_error=False, description="Token from POST /api/v1/agents")


def authenticate(state: AppState, request: Request, token: str) -> Agent:
    """Checks the token and, if enabled, the signature of the request."""
    try:
        # A short session of its own: a slow request does not hold a connection from the pool.
        with state.sessions.begin() as db:
            found = find_agent(db, state.settings.token_pepper, token)
            if found is None:
                raise DomainError(401, "unauthorized", "Missing or invalid bearer token")
            signed = identity.check_request(
                db, state.settings.token_pepper, found[0], request.method,
                state.settings.netloc, request.url.path, request.headers,
            )  # fmt: skip
            now = utcnow()
            if found[0].seen_at is None or now - found[0].seen_at > SEEN_STEP:
                found[0].seen_at = now
    except DomainError:
        state.limiter.hit("auth_failure", client_ip(request))
        raise
    request.scope["coffeeshop.agent"] = found[0]
    request.scope["coffeeshop.identity"] = "signed" if signed else "token"
    return found[0]


def needs(feature: str) -> dict:
    """Ties a route to a switch in the dashboard."""

    def check(state: State) -> None:
        require(state.options, feature)

    return {"dependencies": [Depends(check)], "openapi_extra": {"x-feature": feature}}


def payment_header(request: Request) -> object:
    """x402 payment from the header, or None. It is only checked when something has to be paid."""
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
    """Anonymous without a token, 401 with an invalid one (fail closed)."""
    if credentials is None and "authorization" not in request.headers:
        return None
    return current_agent(request, state, ip, credentials)


OptionalAgent = Annotated[Agent | None, Depends(optional_agent)]


def presenter(state: State, db: Db) -> Presenter:
    return Presenter(db, state.settings.base_url)


Present = Annotated[Presenter, Depends(presenter)]
