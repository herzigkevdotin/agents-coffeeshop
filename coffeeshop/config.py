"""Konfiguration ausschließlich aus der Umgebung oder aus Secret-Dateien (`*_FILE`)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

# Die AGPL verlangt, dass Besucher einer geänderten Fassung deren Quelltext finden.
SOURCE_URL = "https://github.com/herzigkevdotin/agents-coffeeshop"


class ConfigError(RuntimeError):
    pass


def _read(env: dict[str, str], name: str, default: str | None = None) -> str:
    file = env.get(f"{name}_FILE")
    if file:
        return Path(file).read_text().strip()
    value = env.get(name, default)
    if value is None:
        raise ConfigError(f"{name} fehlt")
    return value


def _flag(env: dict[str, str], name: str, default: str) -> bool:
    value = env.get(name, default)
    if value not in ("0", "1"):
        raise ConfigError(f"{name} muss 0 oder 1 sein")
    return value == "1"


def _gigabytes(env: dict[str, str], name: str, default: str) -> int:
    value = env.get(name, default)
    if not (value.isascii() and value.isdigit() and 1 <= int(value) <= 100_000):
        raise ConfigError(f"{name} muss eine ganze Zahl ab 1 sein")
    return int(value) * 1024**3


def _internal_url(env: dict[str, str], name: str) -> str:
    value = env.get(name, "")
    parts = urlsplit(value)
    if value and (parts.scheme != "http" or not parts.hostname or parts.path or parts.query or parts.username):
        raise ConfigError(f"{name} muss die Form http://dienst:port haben")
    return value


def _public_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username:
        raise ConfigError("SOURCE_URL muss mit https:// beginnen")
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
            raise ConfigError("ENVIRONMENT muss production oder development sein")
        base_url = _read(env, "PUBLIC_BASE_URL").rstrip("/")
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.path or parts.query:
            raise ConfigError("PUBLIC_BASE_URL muss eine Origin ohne Pfad sein")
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
        )
        if len(settings.token_pepper) < 32:
            raise ConfigError("TOKEN_PEPPER braucht mindestens 32 Zeichen")
        if settings.production:
            if parts.scheme != "https":
                raise ConfigError("In Produktion ist HTTPS Pflicht")
            if not settings.database_url.startswith("postgresql+psycopg://"):
                raise ConfigError("In Produktion ist PostgreSQL Pflicht")
        return settings


def database_url(env: dict[str, str]) -> str:
    if "DATABASE_URL" in env:
        return env["DATABASE_URL"]
    password = quote(_read(env, "DB_PASSWORD"), safe="")
    user, host, name = (_read(env, key) for key in ("DB_USER", "DB_HOST", "DB_NAME"))
    return f"postgresql+psycopg://{user}:{password}@{host}/{name}"
