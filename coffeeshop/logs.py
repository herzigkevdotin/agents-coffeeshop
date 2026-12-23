"""Strukturierte Logs ohne Tokens, IP-Adressen, Query-Strings oder Inhalte."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime

_LOGGER = logging.getLogger("coffeeshop")
_SECRETS = re.compile(r"acs_[A-Za-z0-9_-]{8,}|Bearer\s+[^\s\"\\]+", re.IGNORECASE)
_service = "web"


class RedactingFormatter(logging.Formatter):
    """Zweite Schutzschicht: maskiert Tokens, falls doch einer in eine Meldung gerät."""

    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "fields", None)
        if fields is None:
            # Fremde Bibliotheken: nur Logger-Name und Meldung, kein Traceback.
            fields = {"event": "library", "logger": record.name, "message": record.getMessage()[:300]}
            if record.exc_info and record.exc_info[0]:
                fields["error"] = record.exc_info[0].__name__
        line = {
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "service": _service,
            **fields,
        }
        return _SECRETS.sub("[redacted]", json.dumps(line, ensure_ascii=False, default=str))


def configure_logging(service: str) -> None:
    global _service
    _service = service
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    _LOGGER.setLevel(logging.INFO)


def log(event: str, level: int = logging.INFO, **fields: object) -> None:
    _LOGGER.log(level, event, extra={"fields": {"event": event, **fields}})
