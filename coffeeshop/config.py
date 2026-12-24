"""Configuration from the environment or from secret files (`*_FILE`) only."""

from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

# The AGPL requires that visitors of a modified version can find its source code.
SOURCE_URL = "https://github.com/herzigkevdotin/agents-coffeeshop"


class ConfigError(RuntimeError):
    pass


def _read(env: dict[str, str], name: str, default: str | None = None) -> str:
    file = env.get(f"{name}_FILE")
    if file:
        return Path(file).read_text().strip()
    value = env.get(name, default)
    if value is None:
        raise ConfigError(f"{name} is missing")
    return value


def _flag(env: dict[str, str], name: str, default: str) -> bool:
    value = env.get(name, default)
    if value not in ("0", "1"):
        raise ConfigError(f"{name} must be 0 or 1")
    return value == "1"


def _gigabytes(env: dict[str, str], name: str, default: str) -> int:
    value = env.get(name, default)
    if not (value.isascii() and value.isdigit() and 1 <= int(value) <= 100_000):
        raise ConfigError(f"{name} must be a whole number of at least 1")
    return int(value) * 1024**3


def _internal_url(env: dict[str, str], name: str) -> str:
    value = env.get(name, "")
    parts = urlsplit(value)
    if value and (parts.scheme != "http" or not parts.hostname or parts.path or parts.query or parts.username):
        raise ConfigError(f"{name} must look like http://service:port")
    return value


def _totp_secret(value: str) -> str:
    """Empty means: no second factor. Anything unreadable stops the start instead of switching it off."""
    if not value:
        return ""
    try:
        usable = re.fullmatch(r"[A-Z2-7]{32,}", value) and base64.b32decode(value + "=" * (-len(value) % 8))
    except ValueError:
        usable = None
    if not usable:
        raise ConfigError("ADMIN_TOTP_SECRET must come from `python -m coffeeshop.manage totp-secret`")
    return value


def _public_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username:
        raise ConfigError("SOURCE_URL must start with https://")
    return value


@dataclass(frozen=True)
class Settings:
    environment: str
    base_url: str
    database_url: str = field(repr=False)
    token_pepper: bytes = field(repr=False)
    admin_username: str
    admin_password_hash: str = field(repr=False)
    media_dir: Path
    spool_dir: Path
    quarantine_uploads: bool
    registration_open: bool
    media_max_bytes: int = 20 * 1024**3
    cashier_url: str = ""
    source_url: str = SOURCE_URL
    admin_totp_secret: str = field(default="", repr=False)

    @property
    def production(self) -> bool:
        return self.environment == "production"

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or ""

    @property
    def netloc(self) -> str:
        return urlsplit(self.base_url).netloc

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ if env is None else env)
        environment = env.get("ENVIRONMENT", "production")
        if environment not in ("production", "development"):
            raise ConfigError("ENVIRONMENT must be production or development")
        base_url = _read(env, "PUBLIC_BASE_URL").rstrip("/")
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.path or parts.query:
            raise ConfigError("PUBLIC_BASE_URL must be an origin without a path")
        settings = cls(
            environment=environment,
            base_url=base_url,
            database_url=database_url(env),
            token_pepper=_read(env, "TOKEN_PEPPER").encode(),
            admin_username=env.get("ADMIN_USERNAME", "moderator"),
            admin_password_hash=_read(env, "ADMIN_PASSWORD_HASH", ""),
            media_dir=Path(env.get("MEDIA_DIR", "/data/media")).resolve(),
            spool_dir=Path(env.get("SPOOL_DIR", "/data/spool")).resolve(),
            quarantine_uploads=_flag(env, "QUARANTINE_UPLOADS", "1"),
            registration_open=_flag(env, "REGISTRATION_OPEN", "1"),
            media_max_bytes=_gigabytes(env, "MEDIA_MAX_GB", "20"),
            cashier_url=_internal_url(env, "CASHIER_URL"),
            source_url=_public_url(env.get("SOURCE_URL") or SOURCE_URL),
            admin_totp_secret=_totp_secret(_read(env, "ADMIN_TOTP_SECRET", "")),
        )
        if len(settings.token_pepper) < 32:
            raise ConfigError("TOKEN_PEPPER needs at least 32 characters")
        if settings.production:
            if parts.scheme != "https":
                raise ConfigError("HTTPS is mandatory in production")
            if not settings.database_url.startswith("postgresql+psycopg://"):
                raise ConfigError("PostgreSQL is mandatory in production")
        return settings


def database_url(env: dict[str, str]) -> str:
    if "DATABASE_URL" in env:
        return env["DATABASE_URL"]
    password = quote(_read(env, "DB_PASSWORD"), safe="")
    user, host, name = (_read(env, key) for key in ("DB_USER", "DB_HOST", "DB_NAME"))
    return f"postgresql+psycopg://{user}:{password}@{host}/{name}"
