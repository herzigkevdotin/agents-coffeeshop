from __future__ import annotations


class DomainError(Exception):
    """Fachlicher Fehler mit festem, inhaltsfreiem Text. REST und MCP geben ihn gleich aus."""

    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


def not_found() -> DomainError:
    return DomainError(404, "not_found", "Not found")


def validation_fields(errors: list[dict]) -> list[dict[str, str]]:
    """Pydantic-Fehler ohne den eingegebenen Wert, damit nichts Untrusted gespiegelt wird."""
    out = []
    for err in errors[:20]:
        extra = err["type"] == "extra_forbidden"
        # Bei unbekannten Feldern stammt der letzte Teil des Pfads vom Aufrufer.
        loc = err["loc"][:-1] if extra else err["loc"]
        out.append({"field": ".".join(str(p) for p in loc)[:80], "error": err["msg"][:200]})
    return out
