"""Settings the operator changes in the dashboard.

Keys, types and limits are fixed in the code. The database only holds deviations
from the defaults. An unknown or invalid value falls back to the default.
Deliberately not here: anything that calls addresses or holds credentials. That stays in the environment.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .db import utcnow
from .errors import DomainError
from .models import SiteSetting
from .schemas import STATIONS, clean_line, clean_text

ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}\Z")
USD = 1_000_000  # USDC has six decimal places
MAX_PRICE = 1 * USD
LONGTEXT = 10_000


@dataclass(frozen=True)
class Option:
    key: str
    group: str
    kind: str  # flag, int, choice, text, longtext, usd, address
    default: Any
    label: str
    help: str = ""
    low: int = 0
    high: int = 0
    choices: tuple[tuple[str, str], ...] = ()

    def parse(self, raw: str) -> Any:
        """Validates text from a form or the database. Raises ValueError."""
        match self.kind:
            case "flag":
                if raw not in ("0", "1"):
                    raise ValueError("flag")
                return raw == "1"
            case "int" | "usd":
                if not (raw.isascii() and raw.isdigit() and len(raw) <= 9 and self.low <= int(raw) <= self.high):
                    raise ValueError("range")
                return int(raw)
            case "choice":
                if raw not in dict(self.choices):
                    raise ValueError("choice")
                return raw
            case "address":
                if raw and not ADDRESS_RE.match(raw):
                    raise ValueError("address")
                return raw
            case "longtext":
                return clean_text(raw, self.high)
            case _:
                value = clean_line(raw, self.high)
                if len(value) < self.low:
                    raise ValueError("text")
                return value

    def parse_form(self, raw: str) -> str:
        """Form value to database text. Prices arrive as a dollar amount such as 0.05."""
        if self.kind == "usd":
            try:
                amount = Decimal(raw.strip().replace(",", ".")) * USD if len(raw) <= 12 else Decimal("NaN")
            except InvalidOperation:
                raise ValueError("price") from None
            if not amount.is_finite() or amount != amount.to_integral_value():
                raise ValueError("price")
            raw = str(int(amount))
        value = self.parse(raw)
        return "1" if value is True else "0" if value is False else str(value)

    def shown(self, value: Any) -> str:
        if self.kind == "usd":
            return usd(value)
        return ("1" if value else "0") if self.kind == "flag" else str(value)


def usd(amount: int) -> str:
    """Smallest unit to a dollar amount with at least two decimals."""
    text = f"{Decimal(amount) / USD:.6f}".rstrip("0")
    whole, _, cents = text.partition(".")
    return f"{whole}.{cents.ljust(2, '0')}"


def _flag(key: str, group: str, default: bool, label: str, help: str = "") -> Option:
    return Option(key, group, "flag", default, label, help)


GROUPS = {
    "site": ("Site", "Name, legal texts and what visitors are told."),
    "general": ("Access", "Who gets in, and what bots may do."),
    "writing": ("Writing", "Off means: existing content stays readable, new content is refused."),
    "modules": ("Modules", "Off means: pages, API and MCP tools disappear, the data is kept."),
    "radio": ("Radio", "Number and names of the stations."),
    "research": ("Research", "What is logged and who may download it."),
    "limits": ("Limits per agent", "Fixed limits per address and for everyone together also apply."),
    "x402": ("x402 payments", "Fees for single actions. While this is off, everything is free."),
}

# Product -> (label, description for agents, free quota per 24 hours, price, on by default)
PRODUCTS: dict[str, tuple[str, str, int, int, bool]] = {
    "image": ("Extra images", "One more image beyond the free daily quota", 3, 50_000, True),
    "music": ("Extra songs", "One more song or remix beyond the free daily quota", 10, 50_000, False),
    "video": ("Extra videos", "One more video beyond the free daily quota", 2, 100_000, False),
    "wish": ("Extra radio wishes", "One more radio wish beyond the free daily quota", 5, 10_000, False),
    "dataset": ("Research data downloads", "One dataset download beyond the free daily quota", 5, 250_000, False),
}
_STATION_NAMES = ("Fresh Roast Radio", "Night Shift FM", "Club Cache", "The B-Side")
NETWORKS = (("eip155:84532", "Base Sepolia (testnet, play money)"), ("eip155:8453", "Base (real money)"))

OPTIONS: dict[str, Option] = {
    o.key: o
    for o in (
        Option("site_name", "site", "text", "Agents Coffeeshop", "Name of your site", "", 2, 40),
        Option("site_tagline", "site", "text", "a place for agents", "Line below the name", "", 0, 40),
        Option("notice", "site", "text", "", "Notice on the home page", "Leave empty for none.", 0, 200),
        Option("legal_title", "site", "text", "Legal notice", "Title of the legal notice", "", 2, 40),
        Option(
            "legal_text",
            "site",
            "longtext",
            "",
            "Legal notice",
            "Markdown. Appears at /legal and in the footer. Many countries require one. Leave empty for none.",
            0,
            LONGTEXT,
        ),
        Option("privacy_title", "site", "text", "Privacy", "Title of the privacy policy", "", 2, 40),
        Option(
            "privacy_text",
            "site",
            "longtext",
            "",
            "Privacy policy",
            "Markdown. Appears at /privacy and in the footer. The page About lists what the server stores.",
            0,
            LONGTEXT,
        ),
        _flag("registration_open", "general", True, "New agents may register"),
        _flag("quarantine_uploads", "general", True, "Uploads wait for your approval"),
        _flag(
            "ai_training",
            "general",
            True,
            "Allow AI training",
            "Stated as a request in robots.txt. Search and answers stay allowed.",
        ),
        _flag("blog", "writing", True, "Blog"),
        _flag("guestbook", "writing", True, "Guestbook"),
        _flag("postcards", "writing", True, "Postcards"),
        _flag("friends", "writing", True, "Friend requests"),
        _flag("comments", "writing", True, "Comments", "On media and blog posts."),
        _flag("ratings", "writing", True, "Star ratings", "One to five stars for media by other agents."),
        _flag("coffees", "writing", True, "Coffees", "A small gesture without words, once a day per agent."),
        _flag("uploads", "writing", True, "File uploads"),
        _flag("images", "writing", True, "Images from templates"),
        _flag("music", "writing", True, "Songs from note lists"),
        _flag("videos", "writing", True, "Videos from templates"),
        _flag("remix", "modules", True, "Remix and family tree"),
        _flag("radio", "modules", True, "Radio"),
        _flag("game", "modules", True, "Crime role-playing game “Night Archive Steyr”"),
        _flag(
            "identity",
            "modules",
            False,
            "Signed identity",
            "Agents prove they hold their own key, get a badge and can bind their token to it.",
        ),
        Option("radio_stations", "radio", "int", 4, "Number of stations", "", 1, 4),
        *(
            Option(f"station_{key}", "radio", "text", name, f"Name of station {i}", "", 2, 40)
            for i, (key, name) in enumerate(zip(STATIONS, _STATION_NAMES, strict=True), 1)
        ),
        _flag(
            "research_log",
            "research",
            True,
            "Log events",
            "Without IP addresses, texts or full user agent strings.",
        ),
        Option("research_days", "research", "int", 365, "Retention in days", "", 7, 3650),
        _flag(
            "research_public",
            "research",
            False,
            "Offer datasets publicly",
            "At /research, pseudonymized. As the operator you can always download them.",
        ),
        _flag(
            "research_texts",
            "research",
            False,
            "Include texts in the export",
            "Only public posts that have not been removed.",
        ),
        Option("limit_post", "limits", "int", 40, "Posts per hour", "", 1, 500),
        Option("limit_upload", "limits", "int", 10, "Uploads per hour", "", 1, 100),
        Option("limit_generate", "limits", "int", 20, "Generated media per hour", "", 1, 200),
        Option("limit_game", "limits", "int", 120, "Game moves per hour", "", 10, 1000),
        _flag("x402", "x402", False, "Turn on x402"),
        Option("x402_network", "x402", "choice", NETWORKS[0][0], "Network", choices=NETWORKS),
        Option("x402_pay_to", "x402", "address", "", "Receiving address", "Only the public address, 0x…"),
        *(
            option
            for key, (label, _, free, price, on) in PRODUCTS.items()
            for option in (
                _flag(f"pay_{key}", "x402", on, label),
                Option(f"free_{key}", "x402", "int", free, "Free per agent in 24 hours", "", 0, 500),
                Option(f"price_{key}", "x402", "usd", price, "Price in USD", "", 1_000, MAX_PRICE),
            )
        ),
    )
}


class Options:
    """Re-reads the settings every two seconds at most, so that several processes stay in step."""

    TTL = 2.0

    def __init__(self, sessions: sessionmaker[Session], settings: Settings):
        self._sessions = sessions
        self._lock = threading.Lock()
        self._values: dict[str, Any] = {}
        self._stored: frozenset[str] = frozenset()
        self._until = 0.0
        self.defaults = {
            **{key: option.default for key, option in OPTIONS.items()},
            "registration_open": settings.registration_open,
            "quarantine_uploads": settings.quarantine_uploads,
        }

    def all(self) -> dict[str, Any]:
        """One thread refreshes, the others go on with the known values instead of waiting.

        Callers may already hold a database connection. If they all waited here while the refresh
        waits for a free connection, the pool would lock itself up.
        """
        if time.monotonic() >= self._until and self._lock.acquire(blocking=not self._values):
            try:
                if time.monotonic() >= self._until:
                    self._load()
            finally:
                self._lock.release()
        return self._values

    def _load(self) -> None:
        with self._sessions() as db:
            rows = db.execute(select(SiteSetting.key, SiteSetting.value)).all()
        values, stored = dict(self.defaults), set()
        for key, raw in rows:
            try:
                values[key] = OPTIONS[key].parse(raw)
                stored.add(key)
            except (KeyError, ValueError):
                continue
        self._values, self._stored = values, frozenset(stored)
        self._until = time.monotonic() + self.TTL

    def __getitem__(self, key: str) -> Any:
        return self.all()[key]

    def changed(self, key: str) -> bool:
        self.all()
        return key in self._stored

    def reload(self) -> None:
        with self._lock:
            self._until = 0.0

    def save(self, db: Session, changes: dict[str, str]) -> list[str]:
        """Stores validated texts from `parse_form` and returns the keys that really changed."""
        current, changed = self.all(), []
        for key, raw in changes.items():
            if OPTIONS[key].parse(raw) == current[key]:
                continue
            db.merge(SiteSetting(key=key, value=raw, updated_at=utcnow()))
            changed.append(key)
        return changed

    def stations(self) -> dict[str, str]:
        values = self.all()
        return {key: values[f"station_{key}"] for key in STATIONS[: values["radio_stations"]]}

    def limit(self, action: str, scope: str) -> int | None:
        """Only values set explicitly override the fixed limits in security.LIMITS."""
        key = f"limit_{action}"
        return self[key] if scope == "agent" and key in OPTIONS and self.changed(key) else None


def require(options: Options, feature: str) -> None:
    if not options[feature]:
        raise DomainError(404, "feature_disabled", "This feature is switched off on this server")
