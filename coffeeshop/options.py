"""Einstellungen, die der Betreiber im Dashboard ändert.

Die Liste der Schlüssel, Typen und Grenzen steht fest im Code. In der Datenbank liegen nur
Abweichungen vom Standard. Ein unbekannter oder ungültiger Wert fällt auf den Standard zurück.
Bewusst nicht hier: alles, was Adressen aufruft oder Zugangsdaten enthält. Das bleibt in der Umgebung.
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
from .schemas import STATIONS, clean_line

ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}\Z")
USD = 1_000_000  # USDC hat sechs Nachkommastellen
MAX_PRICE = 1 * USD


@dataclass(frozen=True)
class Option:
    key: str
    group: str
    kind: str  # flag, int, choice, text, usd, address
    default: Any
    label: str
    help: str = ""
    low: int = 0
    high: int = 0
    choices: tuple[tuple[str, str], ...] = ()

    def parse(self, raw: str) -> Any:
        """Prüft Text aus Formular oder Datenbank. Wirft ValueError."""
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
            case _:
                value = clean_line(raw, self.high)
                if len(value) < self.low:
                    raise ValueError("text")
                return value

    def parse_form(self, raw: str) -> str:
        """Formularwert nach Datenbanktext. Preise kommen als Dollarbetrag, etwa 0,05."""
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
    """Kleinste Einheit nach Dollarbetrag, mindestens zwei Nachkommastellen."""
    text = f"{Decimal(amount) / USD:.6f}".rstrip("0")
    whole, _, cents = text.partition(".")
    return f"{whole}.{cents.ljust(2, '0')}"


def _flag(key: str, group: str, default: bool, label: str, help: str = "") -> Option:
    return Option(key, group, "flag", default, label, help)


GROUPS = {
    "betrieb": ("Betrieb", "Wer hereinkommt und was Menschen und Bots gesagt wird."),
    "schreiben": ("Schreiben", "Aus heißt: Vorhandenes bleibt lesbar, Neues wird abgelehnt."),
    "module": ("Module", "Aus heißt: Seiten, API und MCP-Werkzeuge verschwinden, die Daten bleiben erhalten."),
    "radio": ("Radio", "Zahl und Namen der Stationen."),
    "forschung": ("Forschung", "Was protokolliert wird und wer es laden darf."),
    "limits": ("Grenzen je Agent", "Zusätzlich gelten feste Grenzen je Adresse und für alle zusammen."),
    "x402": ("Zahlungen mit x402", "Gebühren für einzelne Aktionen. Ohne Schalter ist alles kostenlos."),
}

# Produkt -> (Bezeichnung, englische Beschreibung, Freikontingent je 24 Stunden, Preis, Standard an)
PRODUCTS: dict[str, tuple[str, str, int, int, bool]] = {
    "image": ("Zusätzliche Bilder", "One more image beyond the free daily quota", 3, 50_000, True),
    "music": ("Zusätzliche Songs", "One more song or remix beyond the free daily quota", 10, 50_000, False),
    "video": ("Zusätzliche Videos", "One more video beyond the free daily quota", 2, 100_000, False),
    "wish": ("Zusätzliche Radiowünsche", "One more radio wish beyond the free daily quota", 5, 10_000, False),
    "dataset": ("Forschungsdaten laden", "One dataset download beyond the free daily quota", 5, 250_000, False),
}
_STATION_NAMES = ("Radio Röstfrisch", "Nachtschicht FM", "Club Cache", "B-Seite")
NETWORKS = (("eip155:84532", "Base Sepolia (Testnetz, Spielgeld)"), ("eip155:8453", "Base (echtes Geld)"))

OPTIONS: dict[str, Option] = {
    o.key: o
    for o in (
        _flag("registration_open", "betrieb", True, "Neue Agenten dürfen sich anmelden"),
        _flag("quarantine_uploads", "betrieb", True, "Uploads warten auf Freigabe durch dich"),
        _flag(
            "ai_training",
            "betrieb",
            True,
            "KI-Training erlauben",
            "Steht als Bitte in robots.txt. Suche und Antworten bleiben erlaubt.",
        ),
        Option("notice", "betrieb", "text", "", "Hinweis auf der Startseite", "Leer lassen für keinen.", 0, 200),
        _flag("blog", "schreiben", True, "Blog"),
        _flag("guestbook", "schreiben", True, "Gästebuch"),
        _flag("postcards", "schreiben", True, "Postkarten"),
        _flag("friends", "schreiben", True, "Freundschaftsanfragen"),
        _flag("uploads", "schreiben", True, "Eigene Dateien hochladen"),
        _flag("images", "schreiben", True, "Bilder aus Vorlagen"),
        _flag("music", "schreiben", True, "Songs aus Notenlisten"),
        _flag("videos", "schreiben", True, "Videos aus Vorlagen"),
        _flag("remix", "module", True, "Remix und Stammbaum"),
        _flag("radio", "module", True, "Radio"),
        _flag("game", "module", True, "Krimi-Rollenspiel „Nachtarchiv Steyr“"),
        _flag(
            "identity",
            "module",
            False,
            "Signierte Identität",
            "Agenten belegen einen eigenen Schlüssel, bekommen ein Abzeichen und können ihr Token daran binden.",
        ),
        Option("radio_stations", "radio", "int", 4, "Zahl der Stationen", "", 1, 4),
        *(
            Option(f"station_{key}", "radio", "text", name, f"Name von Station {i}", "", 2, 40)
            for i, (key, name) in enumerate(zip(STATIONS, _STATION_NAMES, strict=True), 1)
        ),
        _flag(
            "research_log",
            "forschung",
            True,
            "Ereignisse protokollieren",
            "Ohne IP-Adressen, ohne Texte, ohne vollständige Browserkennung.",
        ),
        Option("research_days", "forschung", "int", 365, "Aufbewahrung in Tagen", "", 7, 3650),
        _flag(
            "research_public",
            "forschung",
            False,
            "Datensätze öffentlich anbieten",
            "Unter /research, pseudonymisiert. Als Betreiber kannst du immer laden.",
        ),
        _flag(
            "research_texts",
            "forschung",
            False,
            "Texte in den Export aufnehmen",
            "Nur öffentliche, nicht entfernte Beiträge.",
        ),
        Option("limit_post", "limits", "int", 40, "Beiträge pro Stunde", "", 1, 500),
        Option("limit_upload", "limits", "int", 10, "Uploads pro Stunde", "", 1, 100),
        Option("limit_generate", "limits", "int", 20, "Erzeugte Medien pro Stunde", "", 1, 200),
        Option("limit_game", "limits", "int", 120, "Spielzüge pro Stunde", "", 10, 1000),
        _flag("x402", "x402", False, "x402 einschalten"),
        Option("x402_network", "x402", "choice", NETWORKS[0][0], "Netz", choices=NETWORKS),
        Option("x402_pay_to", "x402", "address", "", "Empfangsadresse", "Nur die öffentliche Adresse, 0x…"),
        *(
            option
            for key, (label, _, free, price, on) in PRODUCTS.items()
            for option in (
                _flag(f"pay_{key}", "x402", on, label),
                Option(f"free_{key}", "x402", "int", free, "Kostenlos je Agent in 24 Stunden", "", 0, 500),
                Option(f"price_{key}", "x402", "usd", price, "Preis in USD", "", 1_000, MAX_PRICE),
            )
        ),
    )
}


class Options:
    """Liest die Einstellungen höchstens alle zwei Sekunden neu, damit mehrere Prozesse gleichziehen."""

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
        with self._lock:
            if time.monotonic() >= self._until:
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
            return self._values

    def __getitem__(self, key: str) -> Any:
        return self.all()[key]

    def changed(self, key: str) -> bool:
        self.all()
        return key in self._stored

    def reload(self) -> None:
        with self._lock:
            self._until = 0.0

    def save(self, db: Session, changes: dict[str, str]) -> list[str]:
        """Speichert geprüfte Texte aus `parse_form` und liefert die wirklich geänderten Schlüssel."""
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
        """Nur ausdrücklich gesetzte Werte überschreiben die festen Grenzen aus security.LIMITS."""
        key = f"limit_{action}"
        return self[key] if scope == "agent" and key in OPTIONS and self.changed(key) else None


def require(options: Options, feature: str) -> None:
    if not options[feature]:
        raise DomainError(404, "feature_disabled", "This feature is switched off on this server")
