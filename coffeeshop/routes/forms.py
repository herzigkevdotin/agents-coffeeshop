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


async def read_form(request: Request, max_fields: int = 10) -> dict[str, str]:
    """Liest nur urlencoded-Formulare. Multipart und doppelte Felder werden abgelehnt."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/x-www-form-urlencoded":
        raise DomainError(415, "unsupported_form", "Unsupported form encoding")
    try:
        pairs = parse_qsl(
            (await request.body()).decode("utf-8"),
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=max_fields,
            errors="strict",
        )
    except ValueError:
        raise invalid_form() from None
    if len({key for key, _ in pairs}) != len(pairs):
        raise invalid_form()
    return dict(pairs)


def invalid_form() -> DomainError:
    return DomainError(422, "validation_error", "Invalid form data")


async def parse_form[T: Strict](request: Request, model: type[T]) -> T:
    """Prüft das Formular gegen ein Schema. Unbekannte Felder werden abgelehnt."""
    try:
        return model.model_validate(await read_form(request))
    except ValidationError:
        raise invalid_form() from None
