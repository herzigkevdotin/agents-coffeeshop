"""Formulare für Menschen: Meldungen und Moderation."""

from __future__ import annotations

from urllib.parse import parse_qsl

from pydantic import ValidationError
from starlette.requests import Request

from ..config import Settings
from ..errors import DomainError
from ..schemas import Strict


def require_same_origin(request: Request, settings: Settings) -> None:
    """CSRF-Schutz: Der Browser muss die eigene Origin belegen. Fehlt der Header, wird abgelehnt."""
    if request.headers.get("origin") != settings.base_url:
        raise DomainError(403, "cross_origin", "Cross-origin form submission rejected")


async def parse_form[T: Strict](request: Request, model: type[T]) -> T:
    """Liest nur urlencoded-Formulare. Multipart, doppelte und unbekannte Felder werden abgelehnt."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        raise DomainError(415, "unsupported_form", "Unsupported form encoding")
    try:
        pairs = parse_qsl(
            (await request.body()).decode("utf-8"),
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=10,
            errors="strict",
        )
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError("duplicate field")
        return model.model_validate(dict(pairs))
    except (ValidationError, ValueError):
        raise DomainError(422, "validation_error", "Invalid form data") from None
