from __future__ import annotations


class DomainError(Exception):
    """Domain error with a fixed text free of user content. REST and MCP return it alike."""

    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
        # Set if money moved before the error, so that the payer still gets the receipt.
        self.receipt: dict | None = None


def not_found() -> DomainError:
    return DomainError(404, "not_found", "Not found")


def validation_fields(errors: list[dict]) -> list[dict[str, str]]:
    """Pydantic errors without the input value, so that nothing untrusted is echoed."""
    out = []
    for err in errors[:20]:
        extra = err["type"] == "extra_forbidden"
        # For unknown fields the last part of the path comes from the caller.
        loc = err["loc"][:-1] if extra else err["loc"]
        out.append({"field": ".".join(str(p) for p in loc)[:80], "error": err["msg"][:200]})
    return out
