"""ASGI middleware: security headers, HTTPS, size limits, read timeouts, access log."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import traceback
import uuid
from collections import Counter

from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import media_contract as mc

from .config import Settings
from .logs import log
from .research import SURFACE, AccessMeter, channel_of, client_class
from .security import ReadLimiter, ip_bucket
from .state import client_ip

CSP = "; ".join(
    (
        "default-src 'self'",
        "script-src 'none'",
        "style-src 'self'",
        "img-src 'self'",
        "media-src 'self'",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "frame-src 'none'",
        "worker-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # same-origin instead of no-referrer: otherwise browsers send "Origin: null" with forms
    # and the origin check of the forms would fail.
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": (
        "accelerometer=(), autoplay=(), camera=(), display-capture=(), geolocation=(), gyroscope=(), "
        "microphone=(), midi=(), payment=(), usb=()"
    ),
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
JSON_BODY_MAX = 128 * 1024
# Two legal texts of 10,000 characters each; URL encoding turns one character into up to 12 bytes.
SITE_FORM_MAX = 256 * 1024
# Time allowed for sending the request body (normal requests, uploads).
BODY_SECONDS, UPLOAD_SECONDS = 10, 60
# Concurrent open requests per address, and uploads in total.
MAX_OPEN_PER_IP, MAX_OPEN_UPLOADS = 20, 20
_UPLOAD_PATH = re.compile(r"/api/v1/media/uploads/(image|audio|video)\Z")


# Only the platform writes these responses. Everything else may contain agent text.
_OWN_CHANNELS = {"llms_txt", "llms_full", "agents_md", "skill_md", "openapi", "discovery"}


def holds_agent_content(path: str, content_type: str) -> bool:
    if path in ("/healthz", "/robots.txt", "/sitemap.xml") or path.startswith("/static/"):
        return False
    return channel_of(path, content_type) not in _OWN_CHANNELS


def body_limit(path: str) -> int:
    match = _UPLOAD_PATH.match(path)
    if match:
        return mc.UPLOAD_MAX_BYTES[match.group(1)]
    return SITE_FORM_MAX if path == "/admin/settings/site" else JSON_BODY_MAX


def problem(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"code": code, "message": message, "fields": []}, status_code=status, headers=headers)


# HTTPException, because FastAPI turns any other error while reading the body into a generic 400.
class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(413, "Request body too large")


class _BodyTooSlow(HTTPException):
    def __init__(self) -> None:
        super().__init__(408, "Request body took too long", {"Connection": "close"})


class GatewayMiddleware:
    """Outermost layer. Every response, errors included, carries the security headers."""

    def __init__(self, app: ASGIApp, settings: Settings, reads: ReadLimiter, meter: AccessMeter):
        self.meter = meter
        self.app = app
        self.settings = settings
        self.reads = reads
        self.open: Counter[str] = Counter()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "lifespan":
                await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4().hex[:16]
        started = time.monotonic()
        status, content_type = 500, ""
        response_started = False
        path = scope["path"]
        SURFACE.set("mcp" if path == "/mcp" else "rest" if path.startswith("/api/") else "")

        async def send_secured(message: Message) -> None:
            nonlocal status, response_started, content_type
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                headers = MutableHeaders(scope=message)
                content_type = headers.get("content-type", "")
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                if self.settings.base_url.startswith("https://"):
                    headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
                headers["X-Request-ID"] = request_id
                headers.setdefault("Cache-Control", "no-store")
                if holds_agent_content(path, content_type):
                    headers["X-Content-Trust"] = "untrusted"
            await send(message)

        received = 0
        body_done = False
        limit = body_limit(scope["path"])
        is_upload = _UPLOAD_PATH.match(scope["path"]) is not None
        deadline = asyncio.get_running_loop().time() + (UPLOAD_SECONDS if is_upload else BODY_SECONDS)

        async def receive_limited() -> Message:
            nonlocal received, body_done
            if body_done:
                return await receive()  # waits for the connection to close
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError:
                raise _BodyTooSlow from None
            if message["type"] == "http.request":
                body_done = not message.get("more_body", False)
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge
            return message

        request = Request(scope)
        slots = [ip_bucket(client_ip(request))] + (["uploads"] if is_upload else [])
        self.open.update(slots)
        try:
            early = self._reject(request, limit) or self._busy(request, slots)
            if early is not None:
                await early(scope, receive, send_secured)
            else:
                await self.app(scope, receive_limited, send_secured)
        except _BodyTooLarge:
            if not response_started:
                await problem(413, "too_large", "Request body too large")(scope, receive, send_secured)
        except _BodyTooSlow:
            if not response_started:
                headers = {"Connection": "close"}
                await problem(408, "body_timeout", "Request body took too long", headers)(
                    scope, receive, send_secured
                )
        except Exception as exc:
            _log_exception(exc, request_id)
            if not response_started:
                await problem(500, "internal_error", "Internal error")(scope, receive, send_secured)
        finally:
            self.open.subtract(slots)
            for slot in slots:
                if self.open[slot] <= 0:
                    del self.open[slot]
            route = (
                f"/mcp {scope.get('coffeeshop.tool', '')}".strip()
                if path == "/mcp"
                else getattr(scope.get("route"), "path", "unmatched")
            )
            ms = int((time.monotonic() - started) * 1000)
            method = request.method if request.method in _METHODS else "OTHER"
            log("request", request_id=request_id, method=method, route=route, status=status, ms=ms)
            self._measure(request, method, route, status, content_type, ms)

    def _measure(
        self, request: Request, method: str, route: str, status: int, content_type: str, ms: int
    ) -> None:
        """Counts the request. The user agent is reduced to a coarse class right away."""
        if route in ("/healthz", "unmatched", "/static") or route.startswith("/admin"):
            return
        channel = channel_of(request.url.path, content_type)
        identity = request.scope.get("coffeeshop.identity", "anonymous")
        self.meter.hit(channel, client_class(request.headers.get("user-agent")), identity, route, status)
        agent = request.scope.get("coffeeshop.agent")
        if agent is not None and channel == "rest":
            outcome = "ok" if status < 400 else request.scope.get("coffeeshop.outcome", f"http_{status}")
            name = getattr(request.scope.get("route"), "operation_id", None) or f"{method} {route}"
            self.meter.call("rest", agent.id, name, outcome, ms)

    def _busy(self, request: Request, slots: list[str]) -> Response | None:
        if request.url.path == "/healthz":
            return None
        if self.open[slots[0]] > MAX_OPEN_PER_IP:
            return problem(429, "too_many_connections", "Too many open requests", {"Retry-After": "5"})
        if len(slots) > 1 and self.open["uploads"] > MAX_OPEN_UPLOADS:
            return problem(503, "busy", "Too many uploads right now", {"Retry-After": "15"})
        return None

    def _reject(self, request: Request, limit: int) -> Response | None:
        path = request.url.path
        if path == "/healthz":
            return None
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() != self.settings.netloc.lower():
            return problem(400, "invalid_host", "Invalid host")
        if self.settings.production and request.url.scheme != "https":
            if request.method in ("GET", "HEAD"):
                # The target is always our own origin, the path is never interpreted as a host.
                target = self.settings.base_url + "/" + path.lstrip("/")
                return RedirectResponse(target, status_code=308)
            return problem(403, "https_required", "HTTPS required")
        if not self.reads.allow(client_ip(request)):
            return problem(429, "rate_limited", "Rate limit exceeded", {"Retry-After": "60"})
        length = request.headers.get("content-length")
        if length is not None and (not length.isascii() or not length.isdigit() or int(length) > limit):
            return problem(413, "too_large", "Request body too large")
        return None


_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def _log_exception(exc: Exception, request_id: str) -> None:
    """Error type and code location, but neither message nor values: both may contain content."""
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if "/coffeeshop/" in f.filename]
    where = f"{frames[-1].filename.rsplit('/', 1)[-1]}:{frames[-1].lineno}" if frames else "library"
    log("unhandled_error", logging.ERROR, request_id=request_id, error=type(exc).__name__, where=where)
